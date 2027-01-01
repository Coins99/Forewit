"""Conservative, local checks for instructions and the object a task describes."""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from mailbrief.domain.analysis import FollowUpEvent, FollowUpKind, FollowUpReview
from mailbrief.text.prepare import clean_generated_text

# Never infer polarity from a fragment such as "cancel the slides" in "do not cancel".
_HISTORY = re.compile(
    r"^\s*(?:-{2,}\s*(?:forwarded|original) message|begin forwarded message:|"
    r"on .{1,400}wrote:|from:\s|_{10,})",
    re.I,
)
_BREAK = re.compile(r"(?<=[.!?;。！？；])\s+|\n{2,}")
_RETRACT = re.compile(
    r"\b(?:ignore|disregard|withdraw|retract)\s+(?:the |my |our )?"
    r"(?:last|previous|earlier)\b|\b(?:scratch that|never mind|nevermind)\b",
    re.I,
)
_INDIRECT_REVERSAL = re.compile(
    r"\b(?:(?:ignore|disregard|withdraw|retract)\s+that|(?:do not|don['’]t)\s+do that|"
    r"(?:keep|still need|still want)\s+(?:it|them))\b(?=\s*(?:[.!?,;]|$))",
    re.I,
)
_UNCERTAIN = re.compile(
    r"\b(?:if|unless|until|would|might|may (?!\d)|maybe|consider|perhaps|could|"
    r"should|suppose|subject to|pending|assuming|possibly|example|quoted|said|wrote|"
    r"not|never|cannot|[a-z]+n't|avoid|refrain|"
    r"no(?! longer (?:need|needed|require|required)\b)|no longer (?:cancelled|due)|"
    r"will be|going to|plan to|wanted to|whether|still need|still want)\b|[?？“”\"]",
    re.I,
)
_OTHER_OBJECT = re.compile(r"\b(?:but|while|whereas|except|or|and)\b|[;/]", re.I)
# A date can contain a comma and a clock can contain a colon. Other boundaries
# must not connect an object in one statement with a predicate in another.
_SUPPORT_BOUNDARY = re.compile(r"\n|[，—]|,(?!\s*[0-9]{4}\b)|:(?![0-9])")
_KEEP = re.compile(r"\b(?:keep|retain|unchanged)\b", re.I)
_EVENTS = {
    FollowUpKind.CANCELLED: re.compile(
        r"\b(?:cancel(?:led|ed)?|withdrawn?|withdraw|called off|call off|scrap(?:ped)?|"
        r"no longer (?:need|needed|require|required))\b",
        re.I,
    ),
    FollowUpKind.DELIVERED: re.compile(
        r"\b(?:here (?:is|are)|attached|enclosed|delivered|finished|completed|"
        r"done|has arrived|have arrived|sent)\b",
        re.I,
    ),
    FollowUpKind.NEW_DEADLINE: re.compile(
        r"\b(?:due|deadline|rescheduled|moved|extended|postponed|pushed back|by)\b", re.I
    ),
}
_WORD = re.compile(r"[^\W_]+(?:[-_][^\W_]+)*")
_STOP = frozenset(
    [
        "a",
        "an",
        "the",
        "this",
        "it",
        "these",
        "those",
        "that",
        "them",
        "one",
        "ones",
        "all",
        "other",
        "item",
        "items",
        "thing",
        "task",
        "work",
        "me",
        "my",
        "our",
        "your",
        "for",
        "from",
        "of",
        "to",
        "in",
        "with",
        "at",
        "on",
        "by",
        "is",
        "are",
        "was",
        "were",
        "has",
        "have",
        "and",
        "or",
        "only",
        "new",
        "revised",
        "last",
        "old",
        "previous",
        "original",
        "updated",
        "just",
        "please",
        "now",
        "due",
        "deadline",
        "cancel",
        "cancelled",
        "canceled",
        "delivered",
        "done",
        "received",
        "attached",
        "here",
        "complete",
        "completed",
        "send",
        "prepare",
        "receive",
        "review",
        "approve",
        "finish",
        "need",
        "update",
    ]
)


def _terms(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.casefold()) if w not in _STOP and len(w) > 1}


def live_clauses(body: str) -> tuple[str, ...]:
    """Ignore prefixed quotations and stop at recognized history headers."""
    lines = []
    for line in body.splitlines():
        if _HISTORY.search(line):
            break
        if not line.lstrip().startswith((">", "|")):
            lines.append(line.strip())
    return tuple(piece.strip() for piece in _BREAK.split("\n".join(lines)) if piece.strip())


def retracts(clauses: Sequence[str]) -> bool:
    return any(_RETRACT.search(c) is not None for c in clauses)


def event_verb(kind: FollowUpKind, quote: str) -> str | None:
    """The shortest supported predicate, for a very small excerpt budget."""
    pattern = _EVENTS.get(kind)
    match = pattern.search(quote) if pattern else None
    return match[0] if match else None


def legacy_object(quote: str) -> str:
    """Legacy synthetic baseline only. Do not guess when several objects are possible."""
    terms = _terms(quote)
    if len(terms) != 1:
        return ""
    return next(m[0] for m in _WORD.finditer(quote) if m[0].casefold() in terms)


def _whole(fragment: str, text: str) -> re.Match[str] | None:
    """Require whole words too. A token 'bill' cannot be taken out of 'billing'."""
    return re.search(r"(?<![\w-])" + re.escape(fragment) + r"(?![\w-])", text, re.I)


@dataclass(frozen=True, slots=True)
class SupportedClause:
    """Temporary source text and spans. The full clause never leaves validation."""

    text: str
    quote: str
    obj: str


def support(
    clauses: Sequence[str], kind: FollowUpKind, quote: str, obj: str
) -> tuple[SupportedClause | None, FollowUpReview | None]:
    """Find a unique positive clause supporting both this object and this kind."""
    if kind not in _EVENTS or not _terms(obj):
        return None, FollowUpReview.AMBIGUOUS
    # A pronoun may refer back to this instruction. Withhold the change without
    # marking all earlier replies in the thread as retracted.
    if any(_INDIRECT_REVERSAL.search(raw) for raw in clauses):
        return None, FollowUpReview.AMBIGUOUS
    matches: set[SupportedClause] = set()
    for raw in clauses:
        piece = clean_generated_text(raw)
        found = _whole(obj, piece)
        if not found:
            continue
        check = piece.replace("’", "'")
        if _UNCERTAIN.search(check) or _RETRACT.search(check):
            return None, FollowUpReview.AMBIGUOUS
        # Check polarity above on the entire sentence, including wrapped
        # conditions. Only the positive evidence must stay in one part.
        parts = [
            part
            for part in map(clean_generated_text, _SUPPORT_BOUNDARY.split(raw))
            if _whole(obj, part)
        ]
        if any(_KEEP.search(part) for part in parts):
            return None, FollowUpReview.AMBIGUOUS
        span = _whole(quote, piece)
        if not span:
            # A separately stated reversal must block a seemingly good excerpt.
            if any(pattern.search(check) for pattern in _EVENTS.values()):
                return None, FollowUpReview.AMBIGUOUS
            continue
        if _OTHER_OBJECT.search(check.rstrip(";")):
            return None, FollowUpReview.AMBIGUOUS
        if not any(_whole(quote, part) for part in parts):
            return None, FollowUpReview.AMBIGUOUS
        if not _EVENTS[kind].search(check) or not _EVENTS[kind].search(quote):
            return None, FollowUpReview.UNSUPPORTED
        if kind is not FollowUpKind.NEW_DEADLINE and not _whole(obj, quote):
            return None, FollowUpReview.UNSUPPORTED
        if any(
            pattern.search(check)
            for other, pattern in _EVENTS.items()
            if other != kind and other != FollowUpKind.NEW_DEADLINE
        ):
            return None, FollowUpReview.AMBIGUOUS
        matches.add(SupportedClause(piece, span[0], found[0]))
    if len(matches) != 1:
        return None, FollowUpReview.AMBIGUOUS if matches else FollowUpReview.UNSUPPORTED
    return matches.pop(), None


@dataclass(frozen=True, slots=True)
class TaskCandidate:
    action_id: int
    title: str
    ownership: str


def match_task(event: FollowUpEvent, tasks: Sequence[TaskCandidate]) -> int | None:
    """Return one supported task among already scope- and freshness-filtered actions."""
    terms = _terms(event.object_text)
    if not terms:
        return None
    # A specific ID is stronger than a free-text title. Never accept part of an ID.
    identifiers = {term for term in terms if re.fullmatch(r"[a-z]{2,}[-_]\d+", term)}
    candidates = {
        task.action_id
        for task in tasks
        if (event.kind != FollowUpKind.DELIVERED or task.ownership == "waiting_for")
        and (identifiers or terms) <= _terms(task.title)
    }
    return candidates.pop() if len(candidates) == 1 else None
