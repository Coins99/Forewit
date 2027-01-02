"""One leased, retry-bounded delivery at a time, always with the approved patch."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from uuid import uuid4

import httpx
from pydantic import ValidationError
from sqlalchemy import select

from .profile import DemoProfile, Refused, atomic
from .schema import MAX_ATTEMPTS, Approval, Command, Envelope, Outbox, Receipt
from .telemetry import span

LEASE_SECONDS = 30
WEBHOOK = "http://n8n:5678/webhook/forewit-approved"

type Send = Callable[[Envelope], Awaitable[Receipt]]


async def n8n(event: Envelope) -> Receipt:
    """No redirects, caller-supplied URLs, proxies, credentials or deferred mail reads."""
    async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
        response = await client.post(WEBHOOK, json=event.model_dump(mode="json"))
        response.raise_for_status()
        return Receipt.model_validate_json(response.content)


@dataclass(frozen=True)
class Claim:
    event: Envelope
    lease: str


def _approved(row: Outbox, command: Command | None) -> Envelope:
    """A damaged payload must never silently change either the patch or the destination."""
    if command is None or row.generation != command.generation:
        raise Refused("Missing approval.")
    event = Envelope.model_validate_json(row.payload)
    approval = Approval.model_validate_json(command.approval)
    expected = approval.preview.patch
    if row.compensation:
        expected = expected.inverse(command.revision)
    if (
        not approval.share
        or row.compensation != command.undone
        or str(approval.preview.generation) != row.generation
        or str(approval.command_id) != row.command_id
        or str(event.event_id) != row.event_id
        or event.patch != expected
        or event.applied_revision != expected.revision + 1
    ):
        raise Refused("Delivery differs from the approval.")
    return event


async def claim(profile: DemoProfile, now: float) -> Claim | None:
    if profile.read_only:
        return None
    async with atomic(profile) as session:
        row = await session.scalar(
            select(Outbox)
            .where(
                Outbox.generation == profile.generation,
                Outbox.due <= now,
                Outbox.state.in_(("queued", "retry", "unknown", "leased")),
            )
            .order_by(Outbox.due, Outbox.event_id)
            .limit(1)
        )
        if row is None:
            return None
        if row.attempts >= row.attempt_limit:
            row.state, row.lease, row.last_error = "review", None, "lease_expired"
            return None
        try:
            command = await session.scalar(
                select(Command).where(Command.command_id == row.command_id)
            )
            event = _approved(row, command)
        except (Refused, ValidationError):
            row.state, row.lease, row.last_error = "review", None, "conflict"
            return None
        row.state, row.lease, row.due = "leased", str(uuid4()), now + LEASE_SECONDS
        row.attempts += 1
        return Claim(event, row.lease)


async def dispatch(profile: DemoProfile, send: Send = n8n, *, now: float | None = None) -> bool:
    current = time.time() if now is None else now
    work = await claim(profile, current)
    if work is None:
        return False
    # Cancellation can leave a lease here. The next attempt reconciles the same event.
    with span("delivery") as trace:
        try:
            async with asyncio.timeout(10):
                result = await send(work.event)
            if result.event_id != work.event.event_id or result.result == "conflict":
                outcome = "conflict"
                trace.outcome("rejected")
            else:
                outcome = "delivered"
                if result.result == "duplicate":
                    trace.outcome("duplicate")
        except (TimeoutError, httpx.TimeoutException):
            outcome = "unknown"
            trace.outcome("timeout")
        except (httpx.HTTPError, OSError, ValidationError):
            outcome = "retry"
            trace.outcome("retry")

        async with atomic(profile) as session:
            row = await session.get(Outbox, str(work.event.event_id))
            if row is None or row.state != "leased" or row.lease != work.lease:
                return False
            row.lease = None
            row.last_error = None if outcome == "delivered" else outcome
            if outcome == "delivered":
                row.state = "delivered"
            elif outcome == "conflict" or row.attempts >= row.attempt_limit:
                row.state = "review"
            else:
                row.state = outcome
                in_batch = MAX_ATTEMPTS - (row.attempt_limit - row.attempts)
                row.due = (time.time() if now is None else now) + 2**in_batch
    return True


async def run_worker(profile: DemoProfile, stop: asyncio.Event) -> None:
    """Drain the current attempt on shutdown. Leave unclaimed work durable."""
    if profile.read_only:
        await stop.wait()
        return
    while not stop.is_set():
        await dispatch(profile)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=1.0)
