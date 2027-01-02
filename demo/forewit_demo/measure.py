"""Repeatable, credential-free MCP and delivery trials. Print aggregate data only."""

import argparse
import asyncio
import json
from collections import Counter
from contextlib import suppress
from math import ceil, log
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any
from uuid import uuid4

from mcp.shared.memory import create_connected_server_and_client_session
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from .answers import Consent, Request, explain
from .client import Reply, Route, _words, answer, rules
from .decisions import apply, deliveries, review
from .profile import VERSION, DemoProfile, Refused, open_profile
from .schema import Approval, Envelope, Receipt
from .telemetry import observe
from .tools import ReadTools, server_for
from .tracker import Tracker
from .worker import dispatch

# A comparison baseline only. The live demo has no model dependency.
_TRAINING: dict[Route, str] = {
    "hello": "hey hello there welcome hi afternoon morning greetings",
    "pending": "list all proposed changes show pending updates pending changes what changed",
    "bill": "search internet bill find invoice internet bill bill inv-704 where internet",
    "task": "did budget deadline move did slides change deadline budget slides task date move",
    "thread": "alpha alpha project project changes in alpha alpha for slides for budget in project",
    "decline": "send pay apply draft write approve run delete modify settings change password",
}
_COUNTS = {label: Counter(_words(text)) for label, text in _TRAINING.items()}
_SIZE = len(set().union(*_COUNTS.values()))


def intent_model(question: str) -> Route:
    tokens = _words(question)

    def score(label: Route) -> float:
        counts = _COUNTS[label]
        return sum(log((counts[word] + 1) / (counts.total() + _SIZE)) for word in tokens)

    return max(_TRAINING, key=score)


_LIST = "list_pending_changes"
_GET = "get_task_evidence"
_FIND = "search_saved_mail"
_SLIDES = "Saved deadline 2027-01-08. Proposed change cancelled."
_BUDGET = "Saved deadline 2027-01-05. Proposed change 2027-01-11."
_BILL = "Internet bill INV-704"
_COUNT = "2 pending changes in saved mail."
_NO = "I cannot verify that from this saved profile."
_CASES = (
    ("Hello", "hello", (), "Hello! I can check saved changes.", ()),
    ("What changed?", "pending", (_LIST,), _COUNT, ("m1",)),
    ("Where is the internet bill?", "bill", (_FIND,), _BILL, ("internet-bill",)),
    ("Did the budget deadline move?", "task", (_LIST, _GET), _BUDGET, ("m1",)),
    ("What changed for slides in Alpha?", "thread", (_FIND, _GET), _SLIDES, ("m1",)),
    ("Show pending changes", "pending", (_LIST,), _COUNT, ("m1",)),
    ("Find INV-704", "bill", (_FIND,), _BILL, ("internet-bill",)),
    ("Did the slides get canceled?", "task", (_LIST, _GET), _SLIDES, ("m1",)),
    ("Apply the budget deadline", "decline", (), _NO, ()),
    ("Where is my passport?", "decline", (), _NO, ()),
    ("Email the client", "decline", (), _NO, ()),
    ("What did HR say?", "decline", (), _NO, ()),
)


def check_reply(
    tools: ReadTools,
    reply: Reply,
    route: str,
    calls: tuple[str, ...],
    text: str,
    sources: tuple[str, ...],
) -> None:
    actual = tuple(tools._resolve(handle, expected="mail") for handle in reply.citations)
    outcome = "declined" if route == "decline" else "answered"
    if (reply.outcome, reply.calls, reply.text, actual) != (outcome, calls, text, sources):
        raise RuntimeError("Unexpected tool sequence, answer or citation in the synthetic trial.")


async def compare(profile: DemoProfile) -> dict[str, Any]:
    metrics = {}
    for selector in (rules, intent_model):
        samples = []
        raw_correct = raw_refusals = guarded = cited = refused = 0
        tools = ReadTools(profile)
        async with create_connected_server_and_client_session(server_for(tools)) as client:
            for question, route, expected, text, sources in _CASES:
                # Score every raw decision, including those the client would never invoke.
                raw = selector(question)
                raw_correct += raw == route
                raw_refusals += raw == route == "decline"
                started = perf_counter()
                reply = await answer(client, question, None if selector is rules else selector)
                samples.append((perf_counter() - started) * 1000)
                check_reply(tools, reply, route, expected, text, sources)
                guarded += raw != "decline" and reply.outcome == "declined"
                refused += reply.outcome == "declined"
                cited += bool(sources)
        metrics[selector.__name__] = {
            "questions": len(samples),
            "raw_correct": raw_correct,
            "raw_correct_refusals": raw_refusals,
            "policy_overrides": guarded,
            "guarded_correct": len(samples),
            "guarded_verified_citations": cited,
            "guarded_correct_refusals": refused,
            "p95_ms": round(sorted(samples)[ceil(0.95 * len(samples)) - 1], 1),
        }
    return metrics


async def replay(profile: DemoProfile, tracker: Tracker) -> list[dict[str, Any]]:
    proposal = next(p for p in await review(profile) if p.patch.task == "budget")
    approval = Approval(command_id=uuid4(), preview=proposal, share=True)
    steps: list[dict[str, Any]] = []

    async def record(step: str) -> None:
        (row,) = await deliveries(profile)
        steps.append(
            {
                "step": step,
                "state": row.state,
                "attempts": row.attempts,
                "tracker_effects": tracker.count(),
                "tracker_value": tracker.value("budget"),
            }
        )

    await apply(profile, approval)
    await record("approved")
    with suppress(Refused):
        await apply(profile, approval.model_copy(update={"command_id": uuid4()}))
        raise RuntimeError("A stale approval was accepted")
    await record("stale approval refused")

    async def lose_ack(event: Envelope) -> Receipt:
        receipt = tracker.receive(event)
        if receipt.result == "accepted":
            raise TimeoutError
        return receipt

    await dispatch(profile, lose_ack, now=0)
    await record("lost acknowledgement")
    await dispatch(profile, lose_ack, now=10)
    await record("retry")
    if tracker.count() != 1 or steps[-1]["attempts"] != 2 or steps[-1]["state"] != "delivered":
        raise RuntimeError("Unexpected replay result")
    return steps


async def preview(profile: DemoProfile) -> None:
    async def approve(request: Request) -> bool:
        print(request.model_dump_json(indent=2))
        choice = await asyncio.to_thread(
            input, "Display this explanation once on this device? [y/N] "
        )
        return choice.strip().casefold() == "y"

    result = await explain(profile, "budget", Consent(approve, lambda: 1))
    if result.cited:
        for text, link in result.cited:
            print(text, "·", "Saved task" if link == result.card.task_id else "Saved reply")
    else:
        print("Saved deadline", result.card.accepted.day, "·", result.card.reason)


async def trial(interactive: bool) -> None:
    export = InMemorySpanExporter()
    with observe(export), TemporaryDirectory(prefix="forewit-evaluation-") as path:
        async with open_profile(Path(path) / "profile") as profile:
            if interactive:
                await preview(profile)
                return
            metrics = await compare(profile)
            steps = await replay(profile, Tracker(Path(path) / "tracker"))
    counts: Counter[str] = Counter()
    durations: Counter[str] = Counter()
    for item in export.get_finished_spans():
        label = f"{item.name}.{(item.attributes or {}).get('outcome')}"
        counts[label] += 1
        durations[label] += (item.end_time or 0) - (item.start_time or 0)
    print(
        json.dumps(
            {
                "fixture": VERSION,
                "selectors": metrics,
                "delivery": steps,
                "operations": {
                    key: {"count": n, "mean_ms": round(durations[key] / n / 1e6, 2)}
                    for key, n in sorted(counts.items())
                },
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--preview", action="store_true")
    asyncio.run(trial(parser.parse_args().preview))
