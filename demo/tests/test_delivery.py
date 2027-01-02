"""The approval boundary and receiver are real. Only network faults are scripted."""

import asyncio
import shutil
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError

from forewit_demo.api import create_app
from forewit_demo.decisions import apply, deliveries, replay, review, snapshot, undo
from forewit_demo.profile import DemoProfile, Refused, open_profile
from forewit_demo.schema import MAX_ATTEMPTS, Approval, Envelope, Outbox, Receipt, Replay, Undo
from forewit_demo.tracker import Tracker, tracker_app
from forewit_demo.worker import claim, dispatch, run_worker
from mailbrief.domain.actions import Action
from mailbrief.services.proposals import ProposalService
from mailbrief.storage.tables import ActionTable


async def approve(profile: DemoProfile, *, share: bool = True) -> Approval:
    change = next(c for c in await review(profile) if c.patch.task == "budget")
    return Approval(command_id=uuid4(), preview=change, share=share)


def reverse(request: Approval) -> Undo:
    return Undo(command_id=request.command_id, generation=request.preview.generation)


async def unused(_: Envelope) -> Receipt:
    raise AssertionError("No dispatch expected")


async def test_local_or_canceled_never_sends(tmp_path: Path) -> None:
    async with open_profile(tmp_path) as profile:
        request = await approve(profile, share=False)
        first, duplicate = await asyncio.gather(apply(profile, request), apply(profile, request))
        assert first == duplicate and first.state == "local" and first.revision == 2
        with pytest.raises(Refused):
            await apply(profile, request.model_copy(update={"share": True}))
        assert not await dispatch(profile, unused)
        assert (await undo(profile, reverse(request))).undone
        shared = await approve(profile)
        assert (await apply(profile, shared)).state == "queued"
        assert (await undo(profile, reverse(shared))).state == "canceled"
        assert not await dispatch(profile, unused)
        assert (await approve(profile)).preview.patch.before == "2027-01-05"


async def test_outbox_insertion_failure_rolls_back_apply(tmp_path: Path) -> None:
    async with open_profile(tmp_path) as profile:
        request = await approve(profile)
        async with profile.database.engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TRIGGER reject_insert BEFORE INSERT ON demo_outbox "
                "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
            )
        with pytest.raises(IntegrityError):
            await apply(profile, request)
        assert request.preview in await review(profile)
        assert not await deliveries(profile)


async def test_local_schedule_is_approved_but_never_shared(tmp_path: Path) -> None:
    async with open_profile(tmp_path) as profile:
        request = await approve(profile)
        expected = request.preview.local_targets
        assert expected and expected.before is expected.suggested_before is None
        assert expected.after == expected.suggested_after == date(2027, 1, 8)
        tampered = request.preview.model_copy(
            update={"local_targets": expected.model_copy(update={"after": None})}
        )
        with pytest.raises(Refused):
            await apply(profile, request.model_copy(update={"preview": tampered}))
        await apply(profile, request)
        async with profile.database.session() as session:
            schedule = await session.execute(
                select(ActionTable.target_date, ActionTable.suggested_target_date).where(
                    ActionTable.public_id == profile.tasks["budget"]
                )
            )
            assert schedule.one() == (expected.after, expected.suggested_after)
        work = await claim(profile, 0)
        assert work and work.event.patch == request.preview.patch
        payload = work.event.model_dump_json()
        assert "target" not in payload and "2027-01-08" not in payload


async def test_unexpected_schedule_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = ProposalService.apply

    async def drift(service: ProposalService, proposal: int, revision: int) -> Action:
        result = await original(service, proposal, revision)
        return result.model_copy(update={"target_date": None})

    async with open_profile(tmp_path) as profile:
        request = await approve(profile)
        monkeypatch.setattr(ProposalService, "apply", drift)
        with pytest.raises(Refused, match="did not match approval"):
            await apply(profile, request)
        assert request.preview in await review(profile)
        assert not await deliveries(profile)


async def test_live_decisions_outlast_closed_history_and_read_in_batches(tmp_path: Path) -> None:
    async with open_profile(tmp_path) as profile:
        count = 0

        @event.listens_for(profile.database.engine.sync_engine, "before_cursor_execute")
        def record(*_: object) -> None:
            nonlocal count
            count += 1

        page = await snapshot(profile)
        assert not page.read_only and len(page.offers) == 2 and not page.history
        assert count <= 6  # One BEGIN, three preview reads and two history reads.
        closed = []
        for _ in range(31):
            slides = next(c for c in await review(profile) if c.patch.task == "slides")
            request = Approval(command_id=uuid4(), preview=slides, share=False)
            await apply(profile, request)
            closed.append(await undo(profile, reverse(request)))
        budget = await approve(profile)
        queued = await apply(profile, budget)
        count = 0
        assert await deliveries(profile) == [queued, *reversed(closed[1:])]
        assert count <= 2
        assert (await undo(profile, reverse(budget))).state == "canceled"


async def test_crash_lost_ack_and_compensating_approval(tmp_path: Path) -> None:
    tracker = Tracker(tmp_path)
    seen = []

    async def send(event: Envelope) -> Receipt:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=tracker_app(tracker)), base_url="http://tracker"
        ) as client:
            response = await client.post("/events", json=event.model_dump(mode="json"))
            receipt = Receipt.model_validate(response.raise_for_status().json())
        seen.append(event)
        if len(seen) == 1:
            raise TimeoutError
        return receipt

    async with open_profile(tmp_path) as profile:
        request = await approve(profile)
        decision = await apply(profile, request)
        assert decision.state == "queued"
    async with open_profile(tmp_path) as resumed:
        assert await dispatch(resumed, send, now=0)
        assert (await deliveries(resumed))[0].state == "unknown"
        assert tracker.count() == 1 and tracker.value("budget") == "2027-01-11"
        with pytest.raises(Refused):
            await undo(resumed, reverse(request))
        assert not await dispatch(resumed, unused, now=1)
        assert await dispatch(resumed, send, now=2)
        assert seen[0] == seen[1] and tracker.count() == 1
        result = (await deliveries(resumed))[0]
        assert result.state == "delivered" and result.attempts == 2
        assert result.compensation and result.compensation.after == "2027-01-05"
        with pytest.raises(Refused):
            await undo(resumed, reverse(request))
        approved = reverse(request).model_copy(update={"compensation": result.compensation})
        assert (await undo(resumed, approved)).undone
        assert (await undo(resumed, approved)).undone
        assert not any(p.patch.task == "budget" for p in await review(resumed))
        assert tracker.value("budget") == "2027-01-11"
        assert await dispatch(resumed, send)
        assert (await approve(resumed)).preview.patch.revision == 3
        assert tracker.count() == 2 and tracker.value("budget") == "2027-01-05"
        assert tracker.receive(seen[-1]).result == "duplicate"
        assert (
            tracker.receive(seen[-1].model_copy(update={"patch": seen[0].patch})).result
            == "conflict"
        )
        assert tracker.value("budget") == "2027-01-05"
        assert not await dispatch(resumed, unused)


async def test_lease_recovery_and_retry_budget(tmp_path: Path) -> None:
    async def fail(_: Envelope) -> Receipt:
        raise ConnectionError

    async with open_profile(tmp_path) as profile:
        request = await approve(profile)
        result = await apply(profile, request)
        assert result.event_id
        lease = await claim(profile, 0)
        assert lease and not await claim(profile, 29)
        with pytest.raises(Refused):
            await undo(profile, reverse(request))
        for step in range(1, MAX_ATTEMPTS):
            assert await dispatch(profile, fail, now=60 * step)
        assert not await dispatch(profile, unused, now=9000)
        terminal = (await deliveries(profile))[0]
        assert terminal.state == "review" and terminal.attempts == MAX_ATTEMPTS
        replay_request = Replay(
            event_id=result.event_id,
            generation=request.preview.generation,
            attempts=terminal.attempts,
        )
        await replay(profile, replay_request)
        assert (await deliveries(profile))[0].attempts == MAX_ATTEMPTS
        with pytest.raises(Refused):
            await replay(profile, replay_request)
        resent = await claim(profile, 9100)
        assert resent and resent.event == lease.event and resent.lease != lease.lease
        for step in range(1, MAX_ATTEMPTS):
            assert await dispatch(profile, fail, now=9100 + 60 * step)
        terminal = (await deliveries(profile))[0]
        assert terminal.can_replay and terminal.attempts == MAX_ATTEMPTS * 2
        with pytest.raises(Refused):
            await replay(profile, replay_request)
        assert not await dispatch(profile, unused, now=9999)
        await replay(profile, replay_request.model_copy(update={"attempts": terminal.attempts}))
        await dispatch(profile, fail, now=10000)
        assert not await claim(profile, 10001)
        retry = await claim(profile, 10002)
        assert retry and retry.event == lease.event


async def test_restored_snapshot_cannot_replay(tmp_path: Path) -> None:
    restored = tmp_path / "restored"
    restored.mkdir()
    async with open_profile(tmp_path) as profile:
        approval = await approve(profile)
        decision = await apply(profile, approval)
        assert decision.event_id
    shutil.copyfile(tmp_path / "synthetic.sqlite3", restored / "synthetic.sqlite3")
    with pytest.raises(Refused):
        async with open_profile(restored):
            pytest.fail("A backup cannot resume delivery")
    async with open_profile(restored, restore=True) as new:
        assert new.generation != profile.generation
        assert not await dispatch(new, unused)
        with pytest.raises(Refused):
            await apply(new, approval)
        with pytest.raises(Refused):
            await replay(
                new,
                Replay(
                    event_id=decision.event_id, generation=approval.preview.generation, attempts=5
                ),
            )
        async with new.database.session() as session:
            assert await session.scalar(select(Outbox.state)) == "quarantined"
    async with open_profile(restored, create=False) as reopened:
        page = await snapshot(reopened)
        assert page.read_only and not page.offers and not await dispatch(reopened, unused)
        (record,) = page.history
        assert record.command_id == decision.command_id and record.state == "quarantined"
        assert not record.can_replay and not record.can_undo
        with pytest.raises(Refused):
            await undo(
                reopened, Undo(command_id=record.command_id, generation=UUID(reopened.generation))
            )
    # Replacing the original database with an older copy also mismatches the external witness.
    async with open_profile(tmp_path) as profile:
        assert await claim(profile, 0)
    shutil.copyfile(restored / "synthetic.sqlite3", tmp_path / "synthetic.sqlite3")
    with pytest.raises(Refused):
        async with open_profile(tmp_path):
            pytest.fail("Stale authority")


async def test_restored_reversal_remains_visible_without_resharing(tmp_path: Path) -> None:
    tracker = Tracker(tmp_path)

    async def send(envelope: Envelope) -> Receipt:
        return tracker.receive(envelope)

    async with open_profile(tmp_path) as profile:
        approval = await approve(profile)
        await apply(profile, approval)
        assert await dispatch(profile, send)
        (done,) = await deliveries(profile)
        reversal = await undo(
            profile, reverse(approval).model_copy(update={"compensation": done.compensation})
        )
    async with (
        open_profile(tmp_path, restore=True) as restored,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(restored)), base_url="http://127.0.0.1"
        ) as client,
    ):
        page = (await client.get("/snapshot")).json()
        assert page["read_only"] and not page["offers"]
        (event_row,) = page["history"]
        assert event_row["undone"] and event_row["state"] == "quarantined"
        assert event_row["event_id"] == str(reversal.event_id)
        assert not event_row["can_replay"] and not event_row["can_undo"]
        payload = approval.model_dump(mode="json")
        payload["preview"]["generation"] = restored.generation
        assert (await client.post("/apply", json=payload)).status_code == 409
        assert not await dispatch(restored, unused)
        assert tracker.count() == 1 and tracker.value("budget") == "2027-01-11"


async def test_fail_closed_on_wrong_profile(tmp_path: Path) -> None:
    path = tmp_path / "synthetic.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE other (id INTEGER PRIMARY KEY)")
    before = path.read_bytes()
    with pytest.raises(Refused):
        async with open_profile(tmp_path):
            pytest.fail("Other database opened")
    assert path.read_bytes() == before


async def test_api_rechecks_preview_and_hides_bad_input(tmp_path: Path) -> None:
    async with (
        open_profile(tmp_path) as profile,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(profile)), base_url="http://127.0.0.1"
        ) as client,
    ):
        assert "Apply and share" in (await client.get("/")).text
        assert (await client.get("/health")).json()["status"] == "synthetic"
        preview = next(
            x for x in (await client.get("/review")).json() if x["patch"]["task"] == "slides"
        )
        body = {"preview": preview, "command_id": str(uuid4()), "share": False}
        altered = dict(preview, patch=dict(preview["patch"], after="open"))
        assert (await client.post("/apply", json=dict(body, preview=altered))).status_code == 409
        invalid = await client.post("/apply", json=dict(body, query="PRIVATE_TEST_MARKER"))
        assert invalid.status_code == 422 and "PRIVATE_TEST_MARKER" not in invalid.text
        assert (await client.post("/apply", json=body)).status_code == 200
        assert (
            await client.post("/apply", json=dict(body, command_id=str(uuid4())))
        ).status_code == 409
        result = (await client.get("/deliveries")).json()[0]
        assert result["state"] == "local" and result["event_id"] is None
        assert (
            await client.post(
                "/undo",
                json={"command_id": result["command_id"], "generation": preview["generation"]},
            )
        ).json()["undone"]


async def test_corrupt_payload_and_shutdown(tmp_path: Path) -> None:
    async with open_profile(tmp_path) as profile:
        request = await approve(profile)
        result = await apply(profile, request)
        async with profile.database.transaction() as session:
            event = await session.get(Outbox, str(result.event_id))
            assert event
            event.payload = event.payload.replace("2027-01-11", "2027-01-12")
        assert not await dispatch(profile, unused)
        assert (await deliveries(profile))[0].state == "review"
        stop = asyncio.Event()
        task = asyncio.create_task(run_worker(profile, stop))
        await asyncio.sleep(0)
        stop.set()
        await asyncio.wait_for(task, timeout=4)
