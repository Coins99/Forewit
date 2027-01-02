"""Review and format two supported facts locally. No external provider is configured."""

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field

from mailbrief.domain.analysis import FollowUpKind
from mailbrief.domain.evidence import TaskEvidence
from mailbrief.services.evidence import task_evidence

from .profile import OWNER, ZONE, DemoProfile, Refused, _check
from .schema import Contract
from .telemetry import span

_ZONE = ZoneInfo(ZONE)


class Fact(Contract):
    label: Literal["saved", "pending"]
    value: str
    citation: str
    excerpts: tuple[str, ...]


class Request(Contract):
    purpose: Literal["explain-task-change"] = "explain-task-change"
    question: str = Field(min_length=1, max_length=200)
    facts: tuple[Fact, ...] = Field(min_length=2, max_length=2)


type CitedText = tuple[tuple[str, str], ...]


@dataclass(frozen=True, repr=False)
class Answer:
    card: TaskEvidence
    # Empty upon refusal, unsupported output, interruption or a stale preview.
    cited: CitedText = ()


@dataclass(frozen=True, repr=False)
class Consent:
    # The approval callback sees exactly the immutable payload the generator would receive.
    approve: Callable[[Request], Awaitable[bool]]
    generation: Callable[[], int]


async def _load(profile: DemoProfile, task: str) -> TaskEvidence:
    with span("retrieval"):
        async with profile.database.session() as session:
            await _check(session, profile)
            return await task_evidence(session, profile.tasks[task], OWNER)


async def explain(
    profile: DemoProfile,
    task: str,
    consent: Consent,
    generate: Callable[[Request], Awaitable[CitedText]] | None = None,
) -> Answer:
    """Format the approved preview directly. Tests can substitute an untrusted formatter."""
    if task not in profile.tasks:
        raise Refused("Unknown task")
    epoch = consent.generation()
    before = await _load(profile, task)
    if not before.can_summarize or len(before.changes) != 1:
        return Answer(before)
    change = before.changes[0]
    if change.kind is not FollowUpKind.NEW_DEADLINE or len(change.sources) != 1:
        return Answer(before)
    (source,) = change.sources
    request = Request(
        question=f"Did the {task} deadline move?",
        facts=(
            Fact(
                label="saved",
                value=before.accepted.display(_ZONE),
                citation=secrets.token_urlsafe(12),
                excerpts=(),
            ),
            Fact(
                label="pending",
                value=change.value.display(_ZONE),
                citation=secrets.token_urlsafe(12),
                excerpts=source.excerpts,
            ),
        ),
    )
    with span("approval_wait") as check:
        approved = await consent.approve(request)
        current = await _load(profile, task)
        if approved is not True or before != current or epoch != consent.generation():
            check.outcome("rejected")
            return Answer(current)
    saved, pending = request.facts
    first, second = f"The task is due {saved.value}.", f"The reply proposes {pending.value}."
    if generate is not None:
        with span("validation") as validation:
            try:
                async with asyncio.timeout(3):
                    result = await generate(request)
            except Exception:
                validation.outcome("failed")
                return Answer(await _load(profile, task))
            current = await _load(profile, task)
            if (
                current != before
                or epoch != consent.generation()
                or result != ((first, saved.citation), (second, pending.citation))
            ):
                validation.outcome("rejected")
                return Answer(current)
    return Answer(current, ((first, current.task_id), (second, source.web_link)))
