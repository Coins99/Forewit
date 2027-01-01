"""Verify independent fallback and re-certification, including a changed child row."""

from collections.abc import Sequence

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.analysis import AnalysisRequest, AnalysisResponse
from mailbrief.domain.bodies import MessageBody
from mailbrief.domain.briefs import BriefRunResult, BriefStatus
from mailbrief.domain.messages import NormalizedMessage
from mailbrief.storage.tables import ActionSuggestionTable, AnalysisTable
from tests.unit.services.ai_fakes import FakeAIProvider, good_action, good_candidate
from tests.unit.services.test_brief_service import (
    BODY,
    ZONE,
    RecordingGate,
    RecordingReader,
    build,
    inbox,
)


def stamped() -> NormalizedMessage:
    return inbox(1)[0].model_copy(
        update={
            "provider_account_id": "acc-1",
            "provider_revision": "17",
            "labels_known": True,
            "label_fingerprint": "inbox",
        }
    )


class StampedReader(RecordingReader):
    def __init__(self, *, partial: bool = False) -> None:
        super().__init__({"m0": BODY})
        self.partial = partial

    async def fetch_message_body(self, provider_message_id: str) -> MessageBody:
        body = await super().fetch_message_body(provider_message_id)
        return body.model_copy(
            update={
                "provider_account_id": "acc-1",
                "provider_revision": "17",
                "labels_known": True,
                "label_fingerprint": "inbox",
                "unreadable_parts": int(self.partial),
            }
        )


def respond(requests: Sequence[AnalysisRequest]) -> AnalysisResponse:
    return AnalysisResponse(
        candidates=tuple(good_candidate(r, actions=(good_action(r),)) for r in requests)
    )


async def run(
    session: AsyncSession,
    expected_ai: bool,
    expected_read: bool,
    *,
    partial: bool = False,
    early: bool = True,
    limit: int = 4000,
    zone: str = ZONE,
) -> BriefRunResult:
    ai = FakeAIProvider([respond] if expected_ai else [])
    reader = StampedReader(partial=partial)
    result = await build(
        session,
        ai,
        RecordingGate(True),
        reader=reader,
        messages=[stamped()],
        body_limit=limit,
        early_reuse=early,
    ).generate(tz_key=zone)
    assert result.status is BriefStatus.SAVED
    assert reader.fetched == (["m0"] if expected_read else [])
    assert ai.calls == int(expected_ai)
    assert result.stats.preflight_hits == int(not expected_read)
    assert result.stats.hash_hits == int(expected_read and not expected_ai)
    assert result.stats.shortlisted == 1
    assert result.digest and len(result.digest.items[0].suggestions) == 1
    return result


@pytest.mark.parametrize("damage", ["title", "position", "deleted", "version", "summary"])
async def test_a_damaged_output_is_repaired_only_by_fresh_analysis(
    session: AsyncSession,
    damage: str,
) -> None:
    await run(session, True, True)
    await run(session, False, False)
    row = await session.scalar(select(AnalysisTable))
    child = await session.scalar(select(ActionSuggestionTable))
    assert row and child and row.verification
    version = row.output_version
    if damage == "deleted":
        await session.delete(child)
    elif damage == "title":
        child.title = "A different action"
    elif damage == "position":
        child.position = 1
    elif damage == "summary":
        row.summary = "A different summary"
    else:
        row.output_version += 1
    await session.commit()
    result = await run(session, True, True)
    assert result.stats.misses == {"invalid": 1}
    assert row.output_version > version
    await run(session, False, False)


async def test_partial_read_does_not_certify_and_first_complete_read_backfills(
    session: AsyncSession,
) -> None:
    await run(session, True, True, partial=True)
    row = await session.scalar(select(AnalysisTable))
    assert row and not row.verification
    await run(session, False, True, partial=True)
    assert not row.verification
    await run(session, False, True)
    assert await session.scalar(select(AnalysisTable.verification))
    await run(session, False, False)


async def test_disable_preflight_then_change_limit_and_zone(session: AsyncSession) -> None:
    await run(session, True, True, early=False)
    await run(session, False, False)
    disabled = await run(session, False, True, early=False)
    assert disabled.stats.misses == {"disabled": 1}
    # Same exact prepared input, but a changed limit must first be verified by reading.
    await run(session, False, True, limit=3500)
    await run(session, False, False, limit=3500)
    await run(session, True, True, limit=3500, zone="America/New_York")
    await run(session, False, False, limit=3500, zone="America/New_York")


async def test_inconsistent_child_must_not_be_certified_after_a_partial_first_read(
    session: AsyncSession,
) -> None:
    await run(session, True, True, partial=True)
    child = await session.scalar(select(ActionSuggestionTable))
    assert child is not None
    child.title = "Unexpected replacement"
    await session.commit()
    repaired = await run(session, True, True)
    assert (
        repaired.digest
        and repaired.digest.items[0].suggestions[0].suggestion.title != "Unexpected replacement"
    )
    await run(session, False, False)
