"""Live grant changes must stop work between consent, dispatch and the next commit."""

import asyncio
from collections.abc import Sequence
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.analysis import AnalysisRequest, AnalysisResponse
from mailbrief.domain.bodies import MessageBody
from mailbrief.domain.briefs import BriefStatus, TransmissionPreview
from mailbrief.domain.digests import SyncProgress, SyncStage
from mailbrief.domain.messages import AccountIdentity
from mailbrief.domain.preferences import AnalysisMode, PreferencesEdit
from mailbrief.errors import ConfigurationError
from mailbrief.infra.tasks import OperationStopped
from mailbrief.ports.dispatch import before_attempt, dispatch_scope
from mailbrief.services.brief import CARRIED_BODY_FAILED, CONSENT_DISCLOSURE_VERSION
from mailbrief.services.brief_permission import BriefPermission
from mailbrief.services.preferences import PreferencesService
from mailbrief.storage.repositories import ConsentRepository
from tests.unit.services.ai_fakes import FakeAIProvider, answer_all
from tests.unit.services.test_analysis_service import make_request
from tests.unit.services.test_automatic_run import account, analyses, permit, saved_brief
from tests.unit.services.test_brief_service import (
    BODY,
    NOW,
    ZONE,
    FakeBodyReader,
    RecordingGate,
    build,
    inbox,
)
from tests.unit.services.test_local_brief import LocalAI, enable
from tests.unit.services.test_sync import FakeEmailProvider


async def change(session: AsyncSession, key: int, kind: str) -> None:
    async with AsyncSession(bind=session.bind) as writer:
        grants = ConsentRepository(writer)
        if kind in ("regrant", "revoke"):
            assert await grants.revoke_all(key, "fake", NOW) == 1
            if kind == "regrant":
                await grants.grant(key, "fake", CONSENT_DISCLOSURE_VERSION, NOW)
                await grants.set_auto_send(key, "fake", CONSENT_DISCLOSURE_VERSION, 2, NOW)
        elif kind == "lower":
            await grants.set_auto_send(key, "fake", CONSENT_DISCLOSURE_VERSION, 1, NOW)
        else:
            edit = (
                PreferencesEdit(analysis_mode=AnalysisMode.LOCAL)
                if kind == "local"
                else PreferencesEdit(excluded_senders=(inbox()[0].sender.address,))
            )
            await PreferencesService(writer).save(edit, 0)
        await writer.commit()


@pytest.mark.parametrize("kind", ["revoke", "regrant", "lower", "sender", "local"])
async def test_permission_changed_while_preview_open(session: AsyncSession, kind: str) -> None:
    owner = await permit(session, 2)

    class OpenGate(RecordingGate):
        async def confirm(self, preview: TransmissionPreview) -> bool:
            await change(session, owner.id, kind)
            return True

    ai = FakeAIProvider()
    result = await build(session, ai, OpenGate(True)).generate(tz_key=ZONE)
    assert result.status is BriefStatus.CANCELLED
    assert result.ai_calls == ai.calls == await analyses(session) == 0
    assert await saved_brief(session, owner) is None


@pytest.mark.parametrize("kind", ["revoke", "regrant", "lower", "sender", "local"])
async def test_in_flight_revocation_discards_valid_response_and_stops_next_batch(
    session: AsyncSession, kind: str
) -> None:
    owner = await permit(session, 2)

    class UpdatingAI(FakeAIProvider):
        async def analyze(self, requests: Sequence[AnalysisRequest]) -> AnalysisResponse:
            response = await super().analyze(requests)
            await change(session, owner.id, kind)
            return response

    ai = UpdatingAI([answer_all()])
    result = await build(session, ai, RecordingGate(True), batch_size=1).generate(
        tz_key=ZONE, automatic=True
    )
    assert result.status is BriefStatus.CANCELLED
    assert ai.calls == result.ai_calls == result.stats.unique_sent == 1
    assert await analyses(session) == 0 and await saved_brief(session, owner) is None


async def test_changed_provider_account_with_identical_display_email_stops_run(
    session: AsyncSession,
) -> None:
    class Swapped(FakeEmailProvider):
        async def current_account(self) -> AccountIdentity:
            return (await self.connect()).model_copy(update={"provider_account_id": "other"})

    ai = FakeAIProvider()
    result = await build(session, ai, RecordingGate(True), email=Swapped([inbox()])).generate(
        tz_key=ZONE
    )
    assert result.status is BriefStatus.CANCELLED
    assert result.stats.unique_sent == ai.calls == 0


@pytest.mark.parametrize("change_at_close", ["cancel", "switch", "revoke", "local"])
async def test_dispatch_stops_if_authority_changes_while_permission_reader_closes(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, change_at_close: str
) -> None:
    owner = await permit(session, 2)
    cancel = asyncio.Event()
    switched = False
    changed = False

    class Mail(FakeEmailProvider):
        async def current_account(self) -> AccountIdentity:
            account = await self.connect()
            if switched:
                return account.model_copy(update={"provider_account_id": "another"})
            return account

    class Reader(AsyncSession):
        async def close(self) -> None:
            nonlocal switched, changed
            await super().close()
            if change_at_close == "cancel":
                cancel.set()
            elif change_at_close == "switch":
                switched = True
            elif not changed:
                await change(session, owner.id, change_at_close)
                changed = True

    permission = await BriefPermission.capture(
        session,
        Mail(),
        owner,
        "fake",
        CONSENT_DISCLOSURE_VERSION,
        await PreferencesService(session).get(),
        cancel,
    )
    assert await permission.allowed()
    monkeypatch.setattr("mailbrief.services.brief_permission.AsyncSession", Reader)
    with dispatch_scope(permission.allowed), pytest.raises(OperationStopped):
        await before_attempt()
    assert switched or changed or cancel.is_set()


@pytest.mark.parametrize("failure", ["disconnect", "error"])
async def test_first_grant_rolls_back_if_the_account_cannot_be_confirmed_under_lock(
    session: AsyncSession, failure: str
) -> None:
    owner = await account(session)
    owner_id = owner.id

    class Disconnecting(FakeEmailProvider):
        async def current_account(self) -> AccountIdentity | None:
            # Only the writer sees the new row before the first grant commits.
            row = await ConsentRepository(session).get_active(
                owner_id, "fake", CONSENT_DISCLOSURE_VERSION
            )
            if row is None:
                return await self.connect()
            if failure == "error":
                raise RuntimeError("No account available")
            return None

    permission = await BriefPermission.capture(
        session,
        Disconnecting(),
        owner,
        "fake",
        CONSENT_DISCLOSURE_VERSION,
        await PreferencesService(session).get(),
        None,
    )
    if failure == "error":
        with pytest.raises(RuntimeError, match="No account available"):
            await permission.activate(NOW)
    else:
        assert not await permission.activate(NOW)
    assert permission.first_grant is None and not permission.grant.active
    assert not session.in_transaction()
    repo = ConsentRepository(session)
    assert await repo.get_active(owner_id, "fake", CONSENT_DISCLOSURE_VERSION) is None


async def test_subsets_can_retry_but_a_replaced_or_duplicate_payload_is_refused(
    session: AsyncSession,
) -> None:
    owner = await permit(session, 2)
    permission = await BriefPermission.capture(
        session,
        FakeEmailProvider(),
        owner,
        "fake",
        CONSENT_DISCLOSURE_VERSION,
        await PreferencesService(session).get(),
        None,
    )
    one = make_request()
    two = one.model_copy(update={"message_key": "second"})
    permission.bind((one, two), 2)
    assert permission.accepts((two,)) and permission.accepts((one, two))
    assert not permission.accepts((one, one))
    for field, value in (
        ("subject", "different"),
        ("body_text", "different"),
        ("received_at_utc", one.received_at_utc + timedelta(seconds=1)),
        ("message_key", "new"),
    ):
        assert not permission.accepts((one.model_copy(update={field: value}),))
    permission.bind((one, two), 1)
    assert not await permission.allowed() and not permission.accepts((one,))


async def test_split_retry_and_http_retry_have_separate_message_counts(
    session: AsyncSession,
) -> None:
    ai = FakeAIProvider(
        [AnalysisResponse(candidates=()), answer_all(), answer_all()], attempts_per_call=2
    )
    result = await build(session, ai, RecordingGate(True)).generate(tz_key=ZONE)
    assert result.status is BriefStatus.SAVED
    assert result.stats.provider_attempts == 6 and result.stats.unique_sent == 2
    assert result.stats.retries == 5 and result.stats.input_tokens is None
    assert result.stats.first_result_ms and result.stats.total_ms >= result.stats.first_result_ms


@pytest.mark.parametrize("changed_to_local", [False, True])
async def test_configured_adapter_must_still_match_the_mode_before_sync(
    session: AsyncSession, changed_to_local: bool
) -> None:
    ai = FakeAIProvider() if changed_to_local else LocalAI()
    gate = RecordingGate(True)
    service = build(session, ai, gate)
    if changed_to_local:
        await enable(session)
    with pytest.raises(ConfigurationError):
        await service.generate(tz_key=ZONE)
    assert not gate.previews and ai.calls == 0 and await analyses(session) == 0


async def test_revoke_while_reading_a_body_stops_before_dispatch(session: AsyncSession) -> None:
    owner = await permit(session, 2)

    class RevokingReader(FakeBodyReader):
        async def fetch_message_body(self, provider_message_id: str) -> MessageBody:
            body = await super().fetch_message_body(provider_message_id)
            await change(session, owner.id, "revoke")
            return body

    ai = FakeAIProvider()
    gate = RecordingGate(True)
    service = build(session, ai, gate, messages=inbox(1), reader=RevokingReader({"m0": BODY}))
    result = await service.generate(tz_key=ZONE, automatic=True)
    assert result.status is BriefStatus.CANCELLED
    assert not gate.previews and ai.calls == 0 and await analyses(session) == 0
    assert await saved_brief(session, owner) is None


@pytest.mark.parametrize("unreadable", [False, True])
async def test_automatic_refresh_cannot_drop_a_carried_message_after_a_cache_miss(
    session: AsyncSession, unreadable: bool
) -> None:
    owner = await permit(session, 2)
    first = build(session, FakeAIProvider([answer_all()]), RecordingGate(True), messages=inbox(1))
    assert (await first.generate(tz_key=ZONE)).status is BriefStatus.SAVED
    previous = await saved_brief(session, owner)
    assert previous is not None

    ai = FakeAIProvider(credentials=unreadable)
    gate = RecordingGate(True)
    texts = {"m0": "" if unreadable else "Please send a revised budget.", "m1": BODY}
    result = await build(session, ai, gate, texts=texts).generate(tz_key=ZONE, automatic=True)
    assert result.status is BriefStatus.READY_FOR_REVIEW
    assert result.unrefreshed == result.ready == 1
    assert (result.error_code == CARRIED_BODY_FAILED) == unreadable
    assert (result.coverage is None) == unreadable
    assert not gate.previews and ai.calls == 0
    assert await saved_brief(session, owner) == previous


async def test_cancellation_after_cache_commit_does_not_publish_the_digest(
    session: AsyncSession,
) -> None:
    owner = await permit(session, 2)
    cancel = asyncio.Event()

    def stop(update: SyncProgress) -> None:
        if update.stage is SyncStage.ASSEMBLING:
            cancel.set()

    service = build(session, FakeAIProvider([answer_all()]), RecordingGate(True))
    result = await service.generate(tz_key=ZONE, progress=stop, cancel=cancel)
    assert result.status is BriefStatus.CANCELLED and result.ai_calls == 1
    assert await analyses(session) == 2
    assert await saved_brief(session, owner) is None
