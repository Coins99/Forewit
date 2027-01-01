"""Versioned events and references into excerpts on one analysis only."""

from typing import Literal

from pydantic import Field, StrictInt

from mailbrief.domain.analysis import (
    FOLLOW_UP_EVIDENCE_CHARS,
    MAX_FOLLOW_UPS,
    DeadlineFields,
    FollowUpEvent,
    FollowUpKind,
    FollowUpReview,
    HeldReferences,
    MessageAnalysis,
)
from mailbrief.domain.common import DomainModel

type Span = tuple[StrictInt, StrictInt, StrictInt]


class _Event(DeadlineFields):
    position: StrictInt
    kind: FollowUpKind
    evidence: Span
    object_text: Span


class _Payload(DomainModel):
    version: Literal[1]
    events: tuple[_Event, ...] = Field(max_length=MAX_FOLLOW_UPS)
    excerpts: tuple[str, ...] = Field(max_length=MAX_FOLLOW_UPS * 2)
    review: FollowUpReview | None
    scalar: bool
    held: HeldReferences = ()


def pack_events(analysis: MessageAnalysis) -> dict[str, object] | None:
    """Compact children. Index zero always addresses the parent's existing quote."""
    if not analysis.events and analysis.review_reason is None:
        return None
    pool = [analysis.evidence]
    children = []

    def span(text: str) -> Span:
        for i, excerpt in enumerate(pool):
            start = excerpt.find(text)
            if start != -1:
                return i, start, start + len(text)
        pool.append(text)
        return len(pool) - 1, 0, len(text)

    for position, event in enumerate(analysis.events):
        child = event.model_dump(mode="json", exclude_none=True)
        child.update(
            position=position, evidence=span(event.evidence), object_text=span(event.object_text)
        )
        children.append(child)
    return {
        "version": 1,
        "events": children,
        "excerpts": pool[1:],
        "review": analysis.review_reason,
        "held": analysis.held_references,
        "scalar": bool(analysis.events and analysis.follow_up is not FollowUpKind.NONE),
    }


def unpack_events(
    data: dict[str, object] | None, evidence: str
) -> tuple[tuple[FollowUpEvent, ...], FollowUpReview | None, bool, HeldReferences]:
    """Fail closed on malformed positions, spans or deadlines, including on a cache hit."""
    if data is None:
        return (), None, False, ()
    payload = _Payload.model_validate(data)
    pool = (evidence, *payload.excerpts)
    used = {0}

    def excerpt(span: Span) -> str:
        i, start, end = span
        if not (0 <= i < len(pool) and 0 <= start < end <= len(pool[i])):
            raise ValueError("invalid event support")
        used.add(i)
        return pool[i][start:end]

    events = []
    for position, event in enumerate(payload.events):
        if event.position != position:
            raise ValueError("invalid event position")
        values = event.model_dump(exclude={"position"})
        values.update(evidence=excerpt(event.evidence), object_text=excerpt(event.object_text))
        events.append(FollowUpEvent.model_validate(values))
    if (
        len(used) != len(pool)
        or any(len(text) > FOLLOW_UP_EVIDENCE_CHARS for text in pool[1:])
        or (payload.scalar and len(events) != 1)
    ):
        raise ValueError("invalid event storage")
    return tuple(events), payload.review, payload.scalar, payload.held
