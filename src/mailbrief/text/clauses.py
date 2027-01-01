"""Conservative, local checks for instructions and the object a task describes."""

import hashlib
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
# Do not cut a meridian like "5:30 p. m." in half at its first period.
_BREAK = re.compile(r"(?<=[.!?;。！？；])(?!(?<=\b[ap]\.)\s+m\b)\s+|\n{2,}", re.I)
_RETRACT = re.compile(
    r"(?:please )?(?:ignore|disregard|withdraw|retract) (?:the |my |our )?"
    r"(?:last|previous|earlier) (?:e-?mail|message|reply)\b[.!;]?",
    re.I,
)
_INDIRECT_REVERSAL = re.compile(
    r"\b(?:scratch that|never ?mind|(?:ignore|disregard|withdraw|retract)\s+that|"
    r"(?:do not|don['’]t)\s+do that|"
    r"(?:keep|still need|still want)\s+(?:it|them))\b(?=\s*(?:[.!?,;]|$))",
    re.I,
)
_UNCERTAIN = re.compile(
    r"\b(?:if|unless|until|once|when|after|upon|provided|as soon as|"
    r"would|might|may (?!\d)|maybe|consider|perhaps|could|"
    r"should|suppose|subject to|pending|assuming|possibly|example|quoted|said|wrote|"
    r"not|never|cannot|[a-z]+n't|avoid|refrain|unable|unwilling|incapable|impossible|"
    r"refus(?:e[ds]?|ing|al)|declin(?:e[ds]?|ing)|fail(?:ed|s|ing|ure)?|unsuccessful(?:ly)?|"
    r"tr(?:y|ies|ied|ying) to|attempt(?:ed|s|ing)? to|"
    r"no(?! longer (?:need|needed|require|required)\b)|no longer (?:cancelled|due)|"
    r"will|[a-z]+'ll|going to|plan to|wanted to|whether|still need|still want)\b|[?？“”\"]",
    re.I,
)
# A bare participle can describe requested future work ("get the budget done").
_DELIVERY_ASSERTION = re.compile(
    r"\b(?:here (?:is|are)|(?:has|have) arrived|(?:attached|enclosed) (?:is|are)|"
    r"(?:please )?find (?:attached|enclosed)|"
    r"(?:is|are|was|were|has been|have been|i|we|i've|we've|i have|we have) "
    r"(?:(?:now|already|just) )?(?:attached|enclosed|delivered|finished|completed|done|sent))\b",
    re.I,
)
_DELIVERY_REQUEST = re.compile(
    r"\b(?:make sure|ensure|confirm|verify|must|expect|need|want|request|require)\b", re.I
)
_OTHER_OBJECT = re.compile(r"\b(?:but|while|whereas|except|or|and)\b|[;/]", re.I)
# A date can contain a comma and a clock can contain a colon. Other boundaries
# must not connect an object in one statement with a predicate in another.
_SUPPORT_BOUNDARY = re.compile(r"\n|[，—–]|(?<=\s)-|-(?=\s)|,(?!\s*[0-9]{4}\b)|:(?![0-9])")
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
    words = _WORD.findall(text.casefold())
    # Letters and digits can distinguish otherwise identical tasks. Keep "a" as
    # a label following a noun ("Team A"), but skip the article in "send a report".
    return {
        word
        for i, word in enumerate(words)
        if word not in _STOP or (word == "a" and i > 0 and words[i - 1] not in _STOP)
    }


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
    """Only an explicit, unqualified instruction can retire earlier proposals."""
    return any(_RETRACT.fullmatch(clean_generated_text(c)) for c in clauses)


def unclear_reversal(clauses: Sequence[str]) -> bool:
    """A pronoun or a qualified retraction cannot safely retire the whole thread."""
    for raw in clauses:
        clause = clean_generated_text(raw)
        if _INDIRECT_REVERSAL.search(clause) or (
            _RETRACT.match(clause) and not _RETRACT.fullmatch(clause)
        ):
            return True
    return False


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


def has_joint_support(clauses: Sequence[str], obj: str, quote: str) -> bool:
    """Allow a conflict to block another match only with a local object and quote."""
    return bool(obj and quote) and any(
        _whole(obj, piece) and _whole(quote, piece) for piece in map(clean_generated_text, clauses)
    )


def support(
    clauses: Sequence[str],
    kind: FollowUpKind,
    quote: str,
    obj: str,
    other_quotes: Sequence[str] = (),
) -> tuple[SupportedClause | None, FollowUpReview | None]:
    """Find a unique positive clause supporting both this object and this kind."""
    if kind not in _EVENTS or not _terms(obj):
        return None, FollowUpReview.AMBIGUOUS
    matches: set[SupportedClause] = set()
    for raw in clauses:
        piece = clean_generated_text(raw)
        found = _whole(obj, piece)
        if not found:
            continue
        check = piece.replace("’", "'")
        if _UNCERTAIN.search(check) or _RETRACT.fullmatch(check):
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
            # Each alternate quote must pass validation in its own right. A rejected
            # sibling withholds this object when the candidates are combined.
            if any(_whole(other, piece) for other in other_quotes):
                continue
            # A separately stated reversal must block a seemingly good excerpt.
            if any(pattern.search(check) for pattern in _EVENTS.values()):
                return None, FollowUpReview.AMBIGUOUS
            continue
        if _OTHER_OBJECT.search(check.rstrip(";")):
            return None, FollowUpReview.AMBIGUOUS
        supporting = [part for part in parts if _whole(quote, part)]
        if not supporting:
            return None, FollowUpReview.AMBIGUOUS
        if kind is FollowUpKind.DELIVERED and (
            _DELIVERY_REQUEST.search(check)
            or not all(_DELIVERY_ASSERTION.search(part.replace("’", "'")) for part in supporting)
        ):
            return None, FollowUpReview.UNSUPPORTED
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


def term_fingerprints(text: str) -> tuple[str, ...]:
    """Allow a later task match to be withheld without retaining a rejected excerpt."""
    return tuple(sorted(hashlib.sha256(term.encode()).hexdigest() for term in _terms(text)))


def object_fingerprint(text: str) -> str:
    """Remember a coalesced reference using the same terms as task matching."""
    return hashlib.sha256(" ".join(sorted(_terms(text))).encode()).hexdigest()


def matching_task_ids(event: FollowUpEvent, tasks: Sequence[TaskCandidate]) -> set[int]:
    """Require both an identifier and every other meaningful word in the object."""
    terms = _terms(event.object_text)
    if not terms:
        return set()
    return {
        task.action_id
        for task in tasks
        if (event.kind != FollowUpKind.DELIVERED or task.ownership == "waiting_for")
        and terms <= _terms(task.title)
    }


def match_task(event: FollowUpEvent, tasks: Sequence[TaskCandidate]) -> int | None:
    """Return one supported task among already scope- and freshness-filtered actions."""
    candidates = matching_task_ids(event, tasks)
    return candidates.pop() if len(candidates) == 1 else None
