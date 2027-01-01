"""One brief's transient, content-free diagnostics. Child tasks share only this run."""

from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from time import monotonic
from typing import TYPE_CHECKING

from mailbrief.domain.common import DomainModel
from mailbrief.domain.messages import NormalizedMessage

if TYPE_CHECKING:
    from collections.abc import Coroutine
    from typing import Any

    from mailbrief.domain.briefs import BriefRunResult


class RunStats(DomainModel):
    metadata_reads: int = 0
    full_reads: int = 0
    part_reads: int = 0
    shortlisted: int = 0
    preflight_hits: int = 0
    hash_hits: int = 0
    provider_attempts: int = 0
    unique_sent: int = 0
    retries: int = 0
    deferred: int = 0
    proposal_failures: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    misses: dict[str, int] = {}
    first_result_ms: float | None = None
    total_ms: float = 0.0


@dataclass
class _Run:
    started: float = field(default_factory=monotonic)
    counts: dict[str, int] = field(default_factory=dict)
    misses: dict[str, int] = field(default_factory=dict)
    observed: dict[tuple[int, str], NormalizedMessage | None] = field(
        default_factory=dict, repr=False
    )
    sent: set[str] = field(default_factory=set, repr=False)
    first: float | None = None


_current: ContextVar[_Run | None] = ContextVar("brief_stats", default=None)


def record(metric: str, count: int = 1) -> None:
    run = _current.get()
    if run is not None and metric in {
        "full_reads",
        "metadata_reads",
        "part_reads",
        "shortlisted",
        "hash_hits",
        "preflight_hits",
        "proposal_failures",
        "retries",
    }:
        run.counts[metric] = run.counts.get(metric, 0) + count


def miss(reason: str) -> None:
    run = _current.get()
    if run is not None and reason in {
        "unobserved",
        "uncertified",
        "invalid",
        "changed",
        "disabled",
    }:
        run.misses[reason] = run.misses.get(reason, 0) + 1


def transmitted(keys: Iterable[str]) -> None:
    if (run := _current.get()) is not None:
        run.sent.update(keys)


def first_result() -> None:
    if (run := _current.get()) is not None and run.first is None:
        run.first = (monotonic() - run.started) * 1000


def observe(account_id: int, messages: Iterable[NormalizedMessage]) -> None:
    """Only call after a page commit. Conflicting observations cannot prove a hit."""
    if (run := _current.get()) is None:
        return
    for message in messages:
        scoped = (account_id, message.provider_message_id)
        before = run.observed.get(scoped, message)
        run.observed[scoped] = message if before == message else None


def conflicted(account_id: int, message: NormalizedMessage) -> bool:
    """A missing observation allows a full read. Contradictory metadata does not."""
    run = _current.get()
    return (
        run is not None
        and run.observed.get((account_id, message.provider_message_id), message) is None
    )


def observation(account_id: int, message: NormalizedMessage) -> NormalizedMessage | None:
    run = _current.get()
    if run is None:
        return None
    found = run.observed.get((account_id, message.provider_message_id))
    if found is None or (
        found.provider,
        found.provider_account_id,
        found.sender,
        found.subject,
        found.received_at_utc,
        found.is_in_inbox,
        found.conversation_id,
    ) != (
        message.provider,
        message.provider_account_id,
        message.sender,
        message.subject,
        message.received_at_utc,
        message.is_in_inbox,
        message.conversation_id,
    ):
        return None
    return found


def measured[**P](
    fn: Callable[P, "Coroutine[Any, Any, BriefRunResult]"],
) -> Callable[P, "Coroutine[Any, Any, BriefRunResult]"]:
    @wraps(fn)
    async def wrapped(*args: P.args, **kwargs: P.kwargs) -> "BriefRunResult":
        run = _Run()
        token = _current.set(run)
        try:
            result = await fn(*args, **kwargs)
            if result.digest is not None:
                first_result()
            usage = result.coverage
            stats = RunStats.model_validate(
                dict(
                    run.counts,
                    misses=run.misses,
                    provider_attempts=result.ai_calls,
                    unique_sent=len(run.sent),
                    deferred=result.deferred,
                    input_tokens=usage.input_tokens if usage else None,
                    output_tokens=usage.output_tokens if usage else None,
                    first_result_ms=run.first,
                    total_ms=(monotonic() - run.started) * 1000,
                )
            )
            return result.model_copy(update={"stats": stats})
        finally:
            _current.reset(token)

    return wrapped
