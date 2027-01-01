"""Plan, send and validate AI analysis for the reviewed shortlist, caching every result.

Logs carry counts and error codes only; email and candidate text never reach them.
"""

import asyncio
import hashlib
import json
import logging
import re
import secrets
import unicodedata
from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain import run_stats
from mailbrief.domain.analysis import (
    ACTION_TEXT_MAX_CHARS,
    ANALYSIS_SCHEMA_VERSION,
    EVIDENCE_STORE_CHARS,
    EVIDENCE_TOTAL_CHARS,
    FOLLOW_UP_EVIDENCE_CHARS,
    MAX_ANALYSIS_BATCH,
    MAX_FOLLOW_UPS,
    MAX_SUGGESTION_STEPS,
    MAX_SUGGESTIONS,
    SUGGESTION_EVIDENCE_CHARS,
    SUGGESTION_STEP_MAX_CHARS,
    SUGGESTION_TITLE_MAX_CHARS,
    SUMMARY_MAX_CHARS,
    ActionCandidate,
    ActionSuggestion,
    AIUsage,
    AnalysisCandidate,
    AnalysisProblem,
    AnalysisRequest,
    AnalysisResponse,
    DeadlinePrecision,
    FollowUpCandidate,
    FollowUpEvent,
    FollowUpKind,
    FollowUpReview,
    HeldReferences,
    MessageAnalysis,
)
from mailbrief.domain.bodies import BodyStatus, PreparedBody
from mailbrief.domain.briefs import AnalysisOutcome
from mailbrief.domain.digests import SyncProgress, SyncStage
from mailbrief.domain.messages import NormalizedMessage, RankedMessage
from mailbrief.domain.proof import PREPARATION_VERSION, certificate, output_signature, rules
from mailbrief.infra.tasks import OperationStopped, guarded
from mailbrief.ports.ai_provider import AIProvider
from mailbrief.ports.dispatch import dispatch_scope
from mailbrief.ports.errors import (
    NETWORK_BLOCKED_CODE,
    AIAuthenticationError,
    AICredentialsMissingError,
    AuthenticationRequiredError,
    ProviderError,
    ProviderPermissionError,
    ProviderRateLimitError,
    ProviderRequestRejectedError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ProviderUsageLimitError,
)
from mailbrief.services.deadlines import (
    ZONE_TOKEN_PATTERN,
    InvalidDeadlineError,
    ResolvedDeadline,
    resolve_deadline,
    resolve_deadline_fields,
    suggest_target,
)
from mailbrief.storage.repositories import AnalysisRepository, MessageRepository
from mailbrief.storage.tables import ActionSuggestionTable, AnalysisTable
from mailbrief.storage.verification import backfill, verified_rows
from mailbrief.text.change_dates import source_date
from mailbrief.text.clauses import (
    event_verb,
    has_joint_support,
    legacy_object,
    live_clauses,
    retracts,
    support,
    term_fingerprints,
    unclear_reversal,
)
from mailbrief.text.matching import appears_in
from mailbrief.text.prepare import clean_generated_text, truncate_at_boundary

logger = logging.getLogger(__name__)

_KEY_ATTEMPTS = 64
_QUOTES = "\"'‘’“”"
_ELLIPSES = ("...", "…")
REQUEST_REJECTED = "AI_REQUEST_REJECTED"
OUTPUT_INCOMPLETE = "AI_OUTPUT_INCOMPLETE"
_DETAIL_CODE_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,64}")
KEY_MISSING = "AI_KEY_MISSING"
_WHITESPACE = re.compile(r"\s+")
_IGNORED_CATEGORIES = ("P", "S")  # Unicode punctuation and symbols.
_NO_DEADLINE = ResolvedDeadline(None, DeadlinePrecision.NONE, None, None, None)


def _random_key() -> str:
    return secrets.token_hex(4)


def input_hash(request: AnalysisRequest) -> str:
    """SHA-256 of everything sent for one message except its per-run message key."""
    payload = {
        "subject": request.subject,
        "sender_name": request.sender.name,
        "sender_address": request.sender.address,
        "received_at_utc": request.received_at_utc.isoformat(),
        "timezone_name": request.timezone_name,
        "zone_rules": rules(request.timezone_name),
        "preparation": PREPARATION_VERSION,
        "body_text": request.body_text,
        "body_truncated": request.body_truncated,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _trim_evidence(evidence: str) -> str:
    """Drop the surrounding quotes and trailing ellipsis that providers add when quoting."""
    text = evidence.strip().strip(_QUOTES).strip()
    for ellipsis in _ELLIPSES:
        if text.endswith(ellipsis):
            return text.removesuffix(ellipsis).rstrip().rstrip(_QUOTES).rstrip()
    return text


def _quote(evidence: str, request: AnalysisRequest) -> str | None:
    """The provider's quote as it may be stored, or None when it does not quote the email.

    Matching ignores how words are spaced, so a quote that matches can still carry line
    breaks and separator characters the model wrote between them. It is cleaned like the
    model's other text once it has matched: one line, single spaces.
    """
    trimmed = _trim_evidence(evidence)
    if not appears_in(trimmed, request.subject, request.body_text):
        return None
    return clean_generated_text(trimmed) or None


def _fit(text: str, limit: int) -> str:
    """Text within ``limit`` characters; longer text is cut at a word break and ends in "…"."""
    if len(text) <= limit:
        return text
    return truncate_at_boundary(text, limit - 1)[0] + "…"


def suggestion_fingerprint(title: str) -> str:
    """SHA-256 hex of a title with case, punctuation, symbols and spacing ignored.

    Raises ValueError, whose message is static, when nothing is left to compare.
    """
    folded = unicodedata.normalize("NFKC", title).casefold()
    kept = "".join(
        char for char in folded if not unicodedata.category(char).startswith(_IGNORED_CATEGORIES)
    )
    normalized = _WHITESPACE.sub(" ", kept).strip()
    if not normalized:
        raise ValueError("a suggestion title needs letters or digits")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def validate_candidate(candidate: AnalysisCandidate, request: AnalysisRequest) -> MessageAnalysis:
    """Check an untrusted candidate against its request and build the validated analysis.

    An over-long summary or action is shortened. The evidence must quote the email, and is
    stored at most 300 characters long and never as the whole body: it is cut to under 80%
    of the body. A body of one or two characters, such as "ok", leaves room under that
    share for one character at most, too little for a quote, so it stores no evidence: not
    its own quote, nor its events' or suggestions'. It is still analyzed. Validate events
    first so a long general excerpt cannot consume a supported update's budget.
    Suggested actions are checked one at a time by _suggestions, which drops a
    bad one without failing the message; they get what is left of the evidence budget.
    Raises ValueError (pydantic's ValidationError is one); messages never echo email text.
    """
    if candidate.message_key != request.message_key:
        raise ValueError("the candidate key does not match its request")
    evidence = _quote(candidate.evidence, request)
    if evidence is None:
        raise ValueError("evidence must quote the email")
    # Strictly under the share: a 100-character body stores at most 79 characters.
    budget = max(0, min(EVIDENCE_TOTAL_CHARS, (4 * len(request.body_text) - 1) // 5))
    events, reason, remaining, held = _validated_events(candidate, request, budget)
    evidence_cap = min(EVIDENCE_STORE_CHARS, remaining)
    # Two characters is the shortest a cut quote can be (one, then "…"). A body of one or
    # two characters leaves room for one at most, so the email stores no evidence at all,
    # rather than fail the message, which would send it again every run.
    quotable = evidence_cap >= 2
    stored_evidence = _fit(evidence, evidence_cap) if quotable else ""
    # A general quote can host exact event spans without storing those spans twice.
    if (
        events
        and len(evidence) <= min(EVIDENCE_STORE_CHARS, budget)
        and _stored_characters(evidence, events) <= budget
    ):
        stored_evidence = evidence
    deadline = resolve_deadline(candidate, request)
    action_text = clean_generated_text(candidate.action_text or "")
    budget = budget - _stored_characters(stored_evidence, events) if quotable else 0
    only = events[0] if len(events) == 1 else None
    return MessageAnalysis(
        message_key=request.message_key,
        category=candidate.category,
        summary=_fit(clean_generated_text(candidate.summary), SUMMARY_MAX_CHARS),
        action_required=candidate.action_required,
        action_text=_fit(action_text, ACTION_TEXT_MAX_CHARS) if action_text else None,
        deadline_text=deadline.text,
        deadline_precision=deadline.precision,
        deadline_date=deadline.date,
        deadline_at_utc=deadline.at_utc,
        deadline_timezone=deadline.timezone,
        confidence=candidate.confidence,
        evidence=stored_evidence,
        suggestions=_suggestions(candidate.actions, request, evidence_budget=budget),
        events=events,
        review_reason=reason,
        held_references=held,
        follow_up=only.kind if only is not None else FollowUpKind.NONE,
        follow_up_evidence=only.evidence if only is not None else None,
    )


def _legacy_event(candidate: AnalysisCandidate) -> FollowUpCandidate:
    """Translate the scalar synthetic baseline. Neither active adapter emits scalars."""
    quote = _trim_evidence(candidate.follow_up_evidence or "")
    return FollowUpCandidate(
        kind=candidate.follow_up,
        object_text=legacy_object(quote),
        evidence=quote,
        deadline_text=candidate.deadline_text,
        deadline_date=candidate.deadline_date,
        deadline_time=candidate.deadline_time,
        stated_timezone=candidate.stated_timezone,
    )


def _event_date(
    event: FollowUpCandidate, clause: str, quote: str, request: AnalysisRequest
) -> ResolvedDeadline | None:
    if event.kind is not FollowUpKind.NEW_DEADLINE:
        if any(
            (event.deadline_text, event.deadline_time, event.deadline_date, event.stated_timezone)
        ):
            return None
        return _NO_DEADLINE
    phrase = clean_generated_text(event.deadline_text or "")
    if not appears_in(phrase, quote) or not appears_in(phrase, clause):
        return None
    if event.stated_timezone and not appears_in(event.stated_timezone, phrase):
        return None
    stated = (event.stated_timezone or "").strip().casefold()
    if any(zone[0].casefold() != stated for zone in ZONE_TOKEN_PATTERN.finditer(clause)):
        return None
    received = request.received_at_utc.astimezone(ZoneInfo(request.timezone_name)).date()
    parsed = source_date(clause, phrase, received)
    if parsed is None:
        return None
    day, clock = parsed
    if event.deadline_date and event.deadline_date != day:
        return None
    if event.deadline_time and event.deadline_time != clock:
        return None
    try:
        resolved = resolve_deadline_fields(phrase, day, clock, event.stated_timezone, request)
    except InvalidDeadlineError:
        return None
    if resolved.date is None or resolved.date.isoformat() != day:
        return None
    if clock:
        # A change to an existing task needs a unique instant. A gap can round
        # forward to another time, and a fold gives the same clock two offsets.
        if resolved.at_utc is None or resolved.timezone is None:
            return None
        local = resolved.at_utc.astimezone(ZoneInfo(resolved.timezone))
        if (
            local.time().isoformat(timespec="minutes") != clock
            or local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset()
        ):
            return None
    return resolved


def _validate_event(
    candidate: FollowUpCandidate,
    request: AnalysisRequest,
    clauses: Sequence[str],
    other_quotes: Sequence[str] = (),
) -> tuple[FollowUpEvent | None, FollowUpReview | None]:
    quote = _quote(candidate.evidence, request)
    obj = clean_generated_text(_trim_evidence(candidate.object_text))
    if not quote or not 2 <= len(quote) <= FOLLOW_UP_EVIDENCE_CHARS:
        return None, FollowUpReview.UNSUPPORTED
    if len(obj) > FOLLOW_UP_EVIDENCE_CHARS:
        return None, FollowUpReview.UNSUPPORTED
    clause, reason = support(clauses, candidate.kind, quote, obj, other_quotes)
    if clause is None:
        return None, reason
    deadline = _event_date(candidate, clause.text, clause.quote, request)
    if deadline is None:
        return None, FollowUpReview.UNSUPPORTED
    return FollowUpEvent(
        kind=candidate.kind,
        object_text=clause.obj,
        evidence=clause.quote,
        deadline_text=deadline.text,
        deadline_precision=deadline.precision,
        deadline_date=deadline.date,
        deadline_at_utc=deadline.at_utc,
        deadline_timezone=deadline.timezone,
    ), None


def _stored_characters(general: str, events: Sequence[FollowUpEvent]) -> int:
    """Mirror the exact-substring references used by the retained event records."""
    pool = [general]
    for event in events:
        for span in (event.evidence, event.object_text):
            if not any(span in existing for existing in pool):
                pool.append(span)
    return sum(map(len, pool))


def _compact(event: FollowUpEvent) -> FollowUpEvent:
    """Only after validation, shorten to exact spans. Never glue fragments into a quote."""
    verb = event_verb(event.kind, event.evidence)
    if not verb:
        return event
    quote = verb
    if event.deadline_text:
        first = event.evidence.find(verb)
        last = event.evidence.find(event.deadline_text)
        if last == -1:
            return event
        quote = event.evidence[
            min(first, last) : max(first + len(verb), last + len(event.deadline_text))
        ]
    return event.model_copy(update={"evidence": quote})


def _validated_events(
    candidate: AnalysisCandidate, request: AnalysisRequest, budget: int
) -> tuple[tuple[FollowUpEvent, ...], FollowUpReview | None, int, HeldReferences]:
    clauses = live_clauses(request.body_text)
    retraction = retracts(clauses)
    # An omitted continuation can qualify a command or refer back to it. Keep
    # earlier proposals recoverable rather than treating a partial reply as final.
    if unclear_reversal(clauses) or (
        request.body_truncated
        and (retraction or candidate.events or candidate.follow_up is not FollowUpKind.NONE)
    ):
        return (), FollowUpReview.AMBIGUOUS, budget, ()
    if retraction:
        return (), FollowUpReview.RETRACTED, budget, ()
    proposed = candidate.events
    if candidate.follow_up is not FollowUpKind.NONE:
        if proposed:
            return (), FollowUpReview.AMBIGUOUS, budget, ()
        proposed = (_legacy_event(candidate),)
    if len(proposed) > MAX_FOLLOW_UPS:
        return (), FollowUpReview.OVER_BUDGET, budget, ()
    unique: dict[str, FollowUpEvent] = {}
    conflicts: set[str] = set()
    reason = None
    for raw in proposed:
        obj = clean_generated_text(_trim_evidence(raw.object_text))
        alternates = [
            quote
            for sibling in proposed
            if sibling is not raw
            and sibling.kind == raw.kind
            and clean_generated_text(_trim_evidence(sibling.object_text)).casefold()
            == obj.casefold()
            and (quote := _quote(sibling.evidence, request))
            and 2 <= len(quote) <= FOLLOW_UP_EVIDENCE_CHARS
        ]
        event, rejected = _validate_event(raw, request, clauses, alternates)
        if event is None:
            reason = rejected
            if len(obj) <= FOLLOW_UP_EVIDENCE_CHARS and (
                alternates
                or (
                    rejected is FollowUpReview.AMBIGUOUS
                    and has_joint_support(clauses, obj, _quote(raw.evidence, request) or "")
                )
            ):
                conflicts.add(obj.casefold())
            continue
        key = event.object_text.casefold()
        prior = unique.get(key)
        if prior:
            if not prior.same_change(event):
                conflicts.add(key)
                reason = FollowUpReview.AMBIGUOUS
            elif (len(event.evidence), event.evidence) < (len(prior.evidence), prior.evidence):
                unique[key] = event
            continue
        unique[key] = event
    pool = [event for key, event in unique.items() if key not in conflicts]
    # Reserve two characters for the fitted general quote. Compact only when needed.
    for i in sorted(range(len(pool)), key=lambda i: len(pool[i].evidence), reverse=True):
        if _stored_characters("", pool) <= budget - 2:
            break
        compact = _compact(pool[i])
        smaller = [*pool[:i], compact, *pool[i + 1 :]]
        if _stored_characters("", smaller) < _stored_characters("", pool):
            pool = smaller
    accepted: list[FollowUpEvent] = []
    for event in pool:
        if _stored_characters("", [*accepted, event]) > budget - 2:
            reason = FollowUpReview.OVER_BUDGET
            # A dropped instruction can still contradict another name for this task.
            conflicts.add(event.object_text.casefold())
            continue
        accepted.append(event)
    held = tuple(terms for key in sorted(conflicts) if (terms := term_fingerprints(key)))
    return (
        tuple(accepted),
        reason,
        budget - _stored_characters("", accepted),
        held if accepted else (),
    )


def _suggestions(
    actions: Sequence[ActionCandidate], request: AnalysisRequest, *, evidence_budget: int
) -> tuple[ActionSuggestion, ...]:
    """Up to five suggestions from the candidate actions, in their order.

    An action is skipped when its title has no letters or digits, repeats a kept title
    once case, punctuation and spacing are ignored, or its evidence does not quote the
    email. A deadline that does not check out is dropped and the action kept. A quote is
    stored only while ``evidence_budget`` characters remain, so the message's evidence
    stays within its total; otherwise the suggestion keeps no evidence.
    """
    kept: list[ActionSuggestion] = []
    used: set[str] = set()
    for action in actions:
        if len(kept) == MAX_SUGGESTIONS:
            break
        title = _fit(clean_generated_text(action.title), SUGGESTION_TITLE_MAX_CHARS)
        try:
            fingerprint = suggestion_fingerprint(title)
        except ValueError:
            continue
        evidence = _quote(action.evidence, request)
        if fingerprint in used or evidence is None:
            continue
        try:
            deadline = resolve_deadline_fields(
                action.deadline_text,
                action.deadline_date,
                action.deadline_time,
                action.stated_timezone,
                request,
            )
        except InvalidDeadlineError:
            deadline = _NO_DEADLINE
        stripped = (clean_generated_text(step) for step in action.steps)
        steps = tuple(_fit(step, SUGGESTION_STEP_MAX_CHARS) for step in stripped if step)
        target_date, target_reason = suggest_target(deadline, request)
        quote = _fit(evidence, SUGGESTION_EVIDENCE_CHARS)
        quote_fits = len(quote) <= evidence_budget  # Otherwise the suggestion keeps none.
        if quote_fits:
            evidence_budget -= len(quote)
        kept.append(
            ActionSuggestion(
                position=len(kept),
                title=title,
                ownership=action.ownership,
                effort=action.effort,
                deadline_text=deadline.text,
                deadline_precision=deadline.precision,
                deadline_date=deadline.date,
                deadline_at_utc=deadline.at_utc,
                deadline_timezone=deadline.timezone,
                suggested_target_date=target_date,
                target_reason=target_reason,
                steps=steps[:MAX_SUGGESTION_STEPS],
                evidence=quote if quote_fits else None,
                fingerprint=fingerprint,
            )
        )
        used.add(fingerprint)
    return tuple(kept)


def emit_progress(
    progress: Callable[[SyncProgress], None] | None,
    update: SyncProgress,
) -> None:
    """Report progress; a failing callback is logged by type and never stops the run."""
    if progress is None:
        return
    try:
        progress(update)
    except Exception as exc:
        logger.warning("Progress callback raised %s", type(exc).__name__)


@dataclass(slots=True)
class PlannedMessage:
    """One shortlisted message and what happened to it in this run."""

    # The message, request and analysis carry email text, so they stay out of the repr.
    ranked: RankedMessage = field(repr=False)
    message_row_id: int | None
    request: AnalysisRequest | None = field(repr=False)
    input_hash: str | None
    outcome: AnalysisOutcome | None = None
    analysis: MessageAnalysis | None = field(default=None, repr=False)
    analysis_row_id: int | None = None
    observed: NormalizedMessage | None = field(default=None, repr=False)
    body_limit: int = 0
    backfill_proof: tuple[int, int, str] | None = field(default=None, repr=False)


@dataclass(slots=True)
class AnalysisPlan:
    """Every shortlisted message, in shortlist order."""

    messages: list[PlannedMessage]

    @property
    def to_send(self) -> list[PlannedMessage]:
        """Messages that still need a provider result, in shortlist order."""
        return [message for message in self.messages if message.outcome is None]

    def defer_after(self, limit: int, *, first: Collection[str] = ()) -> int:
        """Keep ``limit`` messages of ``to_send`` and defer the rest; returns how many were
        deferred.

        The messages whose provider message ID is in ``first`` take the places first, then
        the others. The shortlist is in rank order, so within each group the lowest-ranked
        messages are the ones deferred. A deferred message has an outcome, so it is never
        sent, never cached and never in the brief; only the coverage counts it. Messages that
        already have an outcome, such as cached analyses, cost nothing and are untouched.
        """
        if limit < 0:
            raise ValueError("limit cannot be negative")
        # A stable sort: the ``first`` messages lead, and each group keeps its rank order.
        queue = sorted(
            self.to_send, key=lambda item: item.ranked.message.provider_message_id not in first
        )
        over = queue[limit:]
        for message in over:
            message.outcome = AnalysisOutcome.DEFERRED
        return len(over)


@dataclass(frozen=True, slots=True)
class AnalysisRun:
    """The executed plan with usage, call counts, cancellation and an error code.

    ``calls`` counts logical provider calls; ``requests_sent`` counts the HTTP attempts they
    made, including failed and retried ones. ``error_code`` is the code of the error that
    stopped the run; otherwise AI_REQUEST_REJECTED when a rejected request left a message
    out; otherwise AI_OUTPUT_INCOMPLETE when a message failed and an answer was cut off;
    otherwise None.
    """

    messages: tuple[PlannedMessage, ...]
    usage: AIUsage | None
    calls: int
    cancelled: bool
    error_code: str | None
    requests_sent: int = 0
    provider_detail: str | None = None  # See provider_detail(); set with error_code.


@dataclass(slots=True)
class _Tally:
    calls: int = 0
    retries: int = 0
    rejected: int = 0  # Messages left out because the provider rejected their request.
    rejected_detail: str | None = None  # The first such rejection's provider detail.
    incomplete: int = 0  # Answers the provider couldn't finish, usually at the output limit.
    reported: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None

    def add(self, usage: AIUsage | None) -> None:
        if usage is None:
            return
        self.reported = True
        if usage.input_tokens is not None:
            self.input_tokens = (self.input_tokens or 0) + usage.input_tokens
        if usage.output_tokens is not None:
            self.output_tokens = (self.output_tokens or 0) + usage.output_tokens

    def usage(self) -> AIUsage | None:
        if not self.reported:
            return None
        return AIUsage(input_tokens=self.input_tokens, output_tokens=self.output_tokens)


class _Cancelled(Exception):
    """Cancellation was requested before a provider call."""


class _ProviderStopped(Exception):
    """The provider raised an expected error, so no further calls are made."""

    def __init__(self, error_code: str, detail: str | None) -> None:
        super().__init__(error_code)
        self.error_code = error_code
        self.detail = detail


def provider_detail(exc: ProviderError) -> str | None:
    """The HTTP status and sanitized provider code behind an error, never provider text.

    For example "HTTP 403, code permission_denied"; None when neither is known.
    """
    parts: list[str] = []
    status = exc.http_status
    if status is not None and 100 <= status <= 599:
        parts.append(f"HTTP {status}")
    code = exc.provider_error_code
    if code is not None and _DETAIL_CODE_PATTERN.fullmatch(code):
        parts.append(f"code {code}")
    return ", ".join(parts) or None


def provider_error_code(exc: ProviderError) -> str:
    """The AI_* code for an expected provider error; shared with AI drafting."""
    if isinstance(exc, ProviderUsageLimitError):
        return "AI_USAGE_LIMIT"
    if isinstance(exc, AICredentialsMissingError):
        return KEY_MISSING
    if isinstance(exc, AIAuthenticationError | AuthenticationRequiredError):
        return "AI_AUTH_FAILED"
    if isinstance(exc, ProviderPermissionError):
        if exc.provider_error_code == NETWORK_BLOCKED_CODE:
            return "AI_NETWORK_BLOCKED"
        return "AI_PERMISSION_DENIED"
    if isinstance(exc, ProviderRateLimitError):
        return "AI_RATE_LIMITED"
    if isinstance(exc, ProviderTimeoutError):
        return "AI_TIMEOUT"
    if isinstance(exc, ProviderUnavailableError):
        return "AI_SERVER_ERROR"
    if isinstance(exc, ProviderRequestRejectedError):
        return REQUEST_REJECTED
    if isinstance(exc, ProviderResponseError):
        return "AI_PROVIDER_ERROR"
    return "AI_NETWORK_ERROR"


def _request(item: PlannedMessage) -> AnalysisRequest:
    if item.request is None:
        raise RuntimeError("only planned requests can be sent")
    return item.request


def _fail(items: Iterable[PlannedMessage]) -> None:
    for item in items:
        item.outcome = AnalysisOutcome.FAILED


class AnalysisService:
    """Cached, validated AI analysis of one run's shortlist."""

    def __init__(
        self,
        session: AsyncSession,
        provider: AIProvider,
        *,
        batch_size: int = 5,
        key_factory: Callable[[], str] = _random_key,
    ) -> None:
        if not 1 <= batch_size <= MAX_ANALYSIS_BATCH:
            raise ValueError("batch_size must be between 1 and 10")
        self._session = session
        self._provider = provider
        self._batch_size = batch_size
        self._key_factory = key_factory
        self._analyses = AnalysisRepository(session)
        self._messages = MessageRepository(session)

    @property
    def provider_name(self) -> str:
        return self._provider.provider_name

    @property
    def model_name(self) -> str:
        return self._provider.model_name

    @property
    def cache_policy(self) -> tuple[str, str, str]:
        return self.provider_name, self.model_name, self._provider.prompt_version

    @property
    def privacy_notice(self) -> str:
        return self._provider.privacy_notice

    def _proof(
        self,
        message: NormalizedMessage,
        zone: str,
        limit: int,
        digest: str,
        result: MessageAnalysis,
        version: int,
    ) -> str:
        return certificate(
            message,
            zone,
            limit,
            self.provider_name,
            self.model_name,
            self._provider.prompt_version,
            digest,
            result,
            version,
        )

    @staticmethod
    def _decode(
        row: AnalysisTable, key: str, children: Sequence[ActionSuggestionTable]
    ) -> MessageAnalysis | None:
        try:
            if any(
                c.position != i or suggestion_fingerprint(c.title) != c.fingerprint
                for i, c in enumerate(children)
            ):
                return None
            analysis = AnalysisRepository.to_domain(row, message_key=key, suggestions=children)
            if row.verification is not None and row.verification[32:] != output_signature(
                analysis, row.output_version
            ):
                return None
            return analysis
        except (ValueError, TypeError):
            return None

    async def preflight(
        self,
        account_id: int,
        shortlist: Sequence[RankedMessage],
        timezone_name: str,
        body_limit: int,
        *,
        enabled: bool = True,
    ) -> dict[str, PlannedMessage]:
        """A current committed observation and a validated record are both necessary."""
        checked: dict[str, tuple[RankedMessage, NormalizedMessage]] = {}
        for item in shortlist:
            seen = run_stats.observation(account_id, item.message)
            if not enabled:
                run_stats.miss("disabled")
            elif (
                seen is None
                or not seen.labels_known
                or not seen.provider_revision
                or not seen.label_fingerprint
            ):
                run_stats.miss("unobserved")
            else:
                checked[seen.provider_message_id] = (item, seen)
        hits: dict[str, PlannedMessage] = {}
        used: set[str] = set()
        rejected: set[str] = set()
        for identifier, row, children in await verified_rows(
            self._session,
            account_id,
            list(checked),
            self.provider_name,
            self.model_name,
            self._provider.prompt_version,
        ):
            ranked, observed = checked[identifier]
            key = self._unique_key(used)
            analysis = self._decode(row, key, children)
            if analysis is None:
                rejected.add(identifier)
                continue
            if (
                self._proof(
                    observed,
                    timezone_name,
                    body_limit,
                    row.input_hash,
                    analysis,
                    row.output_version,
                )
                != row.verification
            ):
                continue
            if identifier in hits:
                rejected.add(identifier)
                continue
            hits[identifier] = PlannedMessage(
                ranked,
                row.message_id,
                None,
                row.input_hash,
                AnalysisOutcome.REUSED,
                analysis,
                row.id,
            )
        for identifier in checked:
            if identifier in rejected:
                hits.pop(identifier, None)
                run_stats.miss("invalid")
            elif identifier not in hits:
                run_stats.miss("uncertified")
        run_stats.record("preflight_hits", len(hits))
        return hits

    async def plan(
        self,
        *,
        account_id: int,
        shortlist: Sequence[RankedMessage],
        bodies: Sequence[PreparedBody],
        timezone_name: str,
        preflight: dict[str, PlannedMessage] | None = None,
        body_limit: int = 0,
    ) -> AnalysisPlan:
        """Classify every shortlisted message and reuse valid cached results; no provider call."""
        fast = preflight or {}
        unresolved = [i for i in shortlist if i.message.provider_message_id not in fast]
        prepared = {body.provider_message_id: body for body in bodies}
        wanted = [item.message.provider_message_id for item in shortlist]
        if (
            len(prepared) != len(bodies)
            or len(set(wanted)) != len(wanted)
            or prepared.keys() & fast.keys()
            or (prepared.keys() | fast.keys()) != set(wanted)
        ):
            raise ValueError("prepared bodies must match the shortlist one to one")
        discarded = {key for key, body in prepared.items() if body.discarded}
        if discarded:
            # Confirmed provider removals must take effect even if the brief
            # is subsequently cancelled or never reaches publication.
            await self._messages.confirm_discard(account_id, discarded)
            await self._session.commit()
        used_keys = {h.analysis.message_key for h in fast.values() if h.analysis is not None}
        resolved = fast.copy()
        for ranked in unresolved:
            identifier = ranked.message.provider_message_id
            body = prepared[identifier]
            seen = run_stats.observation(account_id, ranked.message)
            if body.status is BodyStatus.READY and (
                run_stats.conflicted(account_id, ranked.message)
                or seen is not None
                and (
                    (
                        seen.provider_revision
                        and body.provider_revision
                        and seen.provider_revision != body.provider_revision
                    )
                    or (
                        seen.label_fingerprint
                        and body.label_fingerprint
                        and seen.label_fingerprint != body.label_fingerprint
                    )
                )
            ):
                # Do not send a body with stale sender, scope or label metadata.
                run_stats.miss("changed")
                resolved[identifier] = PlannedMessage(
                    ranked, None, None, None, AnalysisOutcome.FAILED
                )
                continue
            item = await self._plan_one(account_id, ranked, body, timezone_name, used_keys)
            if (
                seen is not None
                and body.extraction_complete
                and body_limit > 0
                and seen.labels_known
                and body.labels_known
                and seen.provider_revision
                and seen.provider_revision == body.provider_revision
                and seen.label_fingerprint
                and seen.label_fingerprint == body.label_fingerprint
            ):
                item.observed = seen
                item.body_limit = body_limit
                if item.analysis and item.analysis_row_id is not None and item.input_hash:
                    row = await self._session.get(AnalysisTable, item.analysis_row_id)
                    if row is not None:
                        proof = self._proof(
                            seen,
                            timezone_name,
                            body_limit,
                            item.input_hash,
                            item.analysis,
                            row.output_version,
                        )
                        item.backfill_proof = (row.id, row.output_version, proof)
            resolved[identifier] = item
        return AnalysisPlan([resolved[key] for key in wanted])

    async def _plan_one(
        self,
        account_id: int,
        ranked: RankedMessage,
        body: PreparedBody,
        timezone_name: str,
        used_keys: set[str],
    ) -> PlannedMessage:
        if body.status in (BodyStatus.EMPTY, BodyStatus.UNAVAILABLE):
            return PlannedMessage(ranked, None, None, None, AnalysisOutcome.SKIPPED)
        if body.status is BodyStatus.FAILED:
            return PlannedMessage(ranked, None, None, None, AnalysisOutcome.FAILED)
        message = ranked.message
        request = AnalysisRequest(
            message_key=self._unique_key(used_keys),
            subject=message.subject,
            sender=message.sender,
            received_at_utc=message.received_at_utc,
            timezone_name=timezone_name,
            body_text=body.text,
            body_truncated=body.truncated,
        )
        request_hash = input_hash(request)
        row = await self._messages.get_by_provider_message_id(
            account_id, message.provider_message_id
        )
        if row is None:
            return PlannedMessage(ranked, None, request, request_hash, AnalysisOutcome.FAILED)
        planned = PlannedMessage(ranked, row.id, request, request_hash)
        cached = await self._analyses.get_cached_analysis(
            message_id=row.id,
            input_hash=request_hash,
            provider=self.provider_name,
            model=self.model_name,
            prompt_version=self._provider.prompt_version,
            schema_version=ANALYSIS_SCHEMA_VERSION,
        )
        if cached is None:
            return planned
        suggestions = await self._analyses.get_suggestions(cached.id)
        planned.analysis = self._decode(cached, request.message_key, suggestions)
        if planned.analysis is None:
            return planned
        run_stats.record("hash_hits")
        planned.outcome = AnalysisOutcome.REUSED
        planned.analysis_row_id = cached.id
        return planned

    def _unique_key(self, used_keys: set[str]) -> str:
        for _ in range(_KEY_ATTEMPTS):
            key = self._key_factory()
            if key not in used_keys:
                used_keys.add(key)
                return key
        raise RuntimeError("could not generate a unique message key")

    async def credentials_available(self) -> bool:
        """Whether the provider has a usable API key; loading it sends nothing."""
        return await self._provider.credentials_available()

    def fail_unsent(self, plan: AnalysisPlan, error_code: str) -> AnalysisRun:
        """Fail every message still waiting for a result without calling the provider."""
        unsent = plan.to_send
        _fail(unsent)
        logger.info("AI analysis skipped for %d messages: %s", len(unsent), error_code)
        return AnalysisRun(
            messages=tuple(plan.messages),
            usage=None,
            calls=0,
            cancelled=False,
            error_code=error_code,
        )

    async def execute(
        self,
        plan: AnalysisPlan,
        *,
        cancel: asyncio.Event | None = None,
        progress: Callable[[SyncProgress], None] | None = None,
        allowed: Callable[[], Awaitable[bool]] | None = None,
        result_ready: Callable[[], Awaitable[None]] | None = None,
        accepts: Callable[[tuple[AnalysisRequest, ...]], bool] | None = None,
    ) -> AnalysisRun:
        """Send unresolved messages in batches, cache valid results and retry misses alone.

        No message gets more than two attempts. Messages missing from a batch's usable
        answer are retried alone at once. A single-message call whose answer is unusable is
        retried once more, after every message has had its first attempt. A rejected
        request is retried one message at a time, and a rejected single message fails
        without a retry. Cancellation is checked before every provider call and leaves
        unsent messages without an outcome. Any other expected provider error stops all
        further calls and fails every message still without an outcome; other exceptions
        propagate.
        """
        pending = plan.to_send
        requests_before = self._provider.requests_sent
        tally = _Tally()
        cancelled = False
        error_code: str | None = None
        detail: str | None = None
        deferred: list[PlannedMessage] = []  # Single-message first attempts to try once more.
        try:
            if accepts is not None and not accepts(tuple(_request(i) for i in pending)):
                raise OperationStopped()
            for start in range(0, len(pending), self._batch_size):
                batch = pending[start : start + self._batch_size]
                retry = await self._call(batch, tally, cancel, progress, allowed, accepts)
                if result_ready is not None:
                    await result_ready()
                if len(batch) == 1:
                    deferred.extend(retry)
                    continue
                for item in retry:
                    tally.retries += 1
                    _fail(await self._call([item], tally, cancel, progress, allowed, accepts))
                    if result_ready is not None:
                        await result_ready()
            for item in deferred:  # Second and last attempts, after every first attempt.
                tally.retries += 1
                _fail(await self._call([item], tally, cancel, progress, allowed, accepts))
                if result_ready is not None:
                    await result_ready()
        except (_Cancelled, OperationStopped):
            cancelled = True
        except _ProviderStopped as stop:
            error_code = stop.error_code
            detail = stop.detail
            _fail(item for item in plan.messages if item.outcome is None)
        analyzed = sum(item.outcome is AnalysisOutcome.ANALYZED for item in plan.messages)
        failed = sum(item.outcome is AnalysisOutcome.FAILED for item in plan.messages)
        if error_code is None and tally.rejected:
            error_code = REQUEST_REJECTED
            detail = tally.rejected_detail
        elif error_code is None and tally.incomplete and failed:
            error_code = OUTPUT_INCOMPLETE
        requests_sent = self._provider.requests_sent - requests_before
        run_stats.record("retries", max(0, requests_sent - tally.calls) + tally.retries)
        logger.info(
            "AI analysis: %d calls, %d requests, %d analyzed, %d failed, cancelled=%s, error=%s",
            tally.calls,
            requests_sent,
            analyzed,
            failed,
            cancelled,
            error_code,
        )
        return AnalysisRun(
            messages=tuple(plan.messages),
            usage=tally.usage(),
            calls=tally.calls,
            cancelled=cancelled,
            error_code=error_code,
            requests_sent=requests_sent,
            provider_detail=detail,
        )

    async def _call(
        self,
        batch: Sequence[PlannedMessage],
        tally: _Tally,
        cancel: asyncio.Event | None,
        progress: Callable[[SyncProgress], None] | None,
        allowed: Callable[[], Awaitable[bool]] | None,
        accepts: Callable[[tuple[AnalysisRequest, ...]], bool] | None,
    ) -> list[PlannedMessage]:
        """Make one provider call, commit its valid results and return the messages to retry."""
        if cancel is not None and cancel.is_set():
            raise _Cancelled
        requests = tuple(_request(item) for item in batch)

        async def authorized() -> bool:
            return (accepts is None or accepts(requests)) and (allowed is None or await allowed())

        if accepts is not None and not accepts(requests):
            raise OperationStopped()
        tally.calls += 1
        try:

            async def send() -> AnalysisResponse:
                previous = self._provider.requests_sent
                try:
                    with dispatch_scope(authorized):
                        return await self._provider.analyze(requests)
                finally:
                    if self._provider.requests_sent > previous:
                        run_stats.transmitted(r.message_key for r in requests)

            response = await guarded(
                send,
                allowed=allowed,
                cancel=cancel if allowed is not None else None,
            )
        except ProviderError as exc:
            code = provider_error_code(exc)
            # INFO: the CLI already reports the failure and its detail to the owner.
            logger.info("AI provider call failed: %s", code)
            if code != REQUEST_REJECTED:
                raise _ProviderStopped(code, provider_detail(exc)) from None
            if len(batch) > 1:
                retry = list(batch)  # Find the refused message by sending one at a time.
            else:
                tally.rejected += 1  # A refused single message is left out, never resent.
                if tally.rejected_detail is None:
                    tally.rejected_detail = provider_detail(exc)
                _fail(batch)
                retry = []
        else:
            tally.add(response.usage)
            if response.problem is AnalysisProblem.INCOMPLETE:
                tally.incomplete += 1
            retry = await self._persist(batch, response)
            if allowed is not None and not await allowed():
                await self._session.rollback()
                raise OperationStopped()
            await self._session.commit()
        emit_progress(
            progress, SyncProgress(stage=SyncStage.ANALYZING, ai_batches_completed=tally.calls)
        )
        return retry

    async def certify_reused(self, plan: AnalysisPlan) -> None:
        """Join the subsequent guarded digest transaction. No writes during planning."""
        for item in plan.messages:
            if item.backfill_proof:
                await backfill(self._session, *item.backfill_proof)

    async def _persist(
        self,
        batch: Sequence[PlannedMessage],
        response: AnalysisResponse,
    ) -> list[PlannedMessage]:
        batch_keys = {_request(item).message_key for item in batch}
        keys = [candidate.message_key for candidate in response.candidates]
        if (
            response.problem is not None
            or len(set(keys)) != len(keys)
            or not set(keys) <= batch_keys
        ):
            logger.info("AI response unusable for a batch of %d", len(batch))
            return list(batch)
        candidates = {candidate.message_key: candidate for candidate in response.candidates}
        retry: list[PlannedMessage] = []
        for item in batch:
            request = _request(item)
            analysis = _validated(candidates.get(request.message_key), request)
            if analysis is None:
                retry.append(item)
                continue
            assert item.message_row_id is not None and item.input_hash is not None
            row = await self._analyses.upsert_analysis(
                message_id=item.message_row_id,
                input_hash=item.input_hash,
                provider=self.provider_name,
                model=self.model_name,
                prompt_version=self._provider.prompt_version,
                schema_version=ANALYSIS_SCHEMA_VERSION,
                analysis=analysis,
            )
            if item.observed is not None:
                row.verification = self._proof(
                    item.observed,
                    request.timezone_name,
                    item.body_limit,
                    item.input_hash,
                    analysis,
                    row.output_version,
                )
            item.analysis = analysis
            item.analysis_row_id = row.id
            item.outcome = AnalysisOutcome.ANALYZED
        if retry:
            logger.info("%d of %d results missing or invalid", len(retry), len(batch))
        return retry


def _validated(
    candidate: AnalysisCandidate | None,
    request: AnalysisRequest,
) -> MessageAnalysis | None:
    if candidate is None:
        return None
    try:
        return validate_candidate(candidate, request)
    except ValueError:
        return None
