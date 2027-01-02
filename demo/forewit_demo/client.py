"""A bounded MCP client. No text returned by a tool can choose another operation."""

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from mcp import ClientSession

from .telemetry import span
from .tools import Data

type Route = Literal["hello", "pending", "bill", "task", "thread", "decline"]
type Selector = Callable[[str], Route]
_SEARCH = "search_saved_mail"
_PENDING = "list_pending_changes"
_EVIDENCE = "get_task_evidence"
_INVOICE = re.compile(r"find (inv-[0-9]+)")


@dataclass(frozen=True)
class Reply:
    outcome: Literal["answered", "declined", "unavailable"]
    text: str
    calls: tuple[str, ...]
    citations: tuple[str, ...] = ()


def _normalized(question: str) -> str:
    return question.casefold().strip().rstrip("?.!")


def rules(question: str) -> Route:
    text = _normalized(question)
    if text in {"hello", "hi", "good morning"}:
        return "hello"
    if text in {"what changed", "what is pending", "list changes", "show pending changes"}:
        return "pending"
    if text in {"where is the internet bill", "find the internet bill"} or _INVOICE.fullmatch(text):
        return "bill"
    if re.fullmatch(
        r"(?:did the |what changed (?:for|on) (?:the )?)?(budget|slides)"
        r"(?: deadline)?(?: move| change| get canceled)?",
        text,
    ):
        return "task"
    if re.fullmatch(
        r"what changed (?:for|on) (?:the )?(?:alpha )?(budget|slides) in alpha"
        r"(?: project)?",
        text,
    ):
        return "thread"
    return "decline"


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9-]+", text.casefold())


async def answer(client: ClientSession, question: str, select: Selector | None = None) -> Reply:
    calls: list[str] = []

    def decline() -> Reply:
        trace.outcome("rejected")
        return Reply("declined", "I cannot verify that from this saved profile.", tuple(calls))

    async def read(name: str, **params: object) -> Data:
        calls.append(name)
        async with asyncio.timeout(4):
            response = await client.call_tool(name, params)
        if response.isError or not response.structuredContent:
            raise ValueError("Tool unavailable")
        return response.structuredContent

    with span("selection") as trace:
        try:
            # Allow only the supported question forms. The model may choose which of the
            # two read paths resolves a task, never a write, arbitrary query or handle.
            boundary = rules(question) if len(question) <= 200 else "decline"
            allowed = select(question) if select and boundary != "decline" else boundary
            permitted = {"task", "thread"} if boundary in {"task", "thread"} else {boundary}
            if allowed == "decline" or allowed not in permitted:
                return decline()
            if allowed == "hello":
                return Reply("answered", "Hello! I can check saved changes.", ())
            if allowed == "bill":
                invoice = _INVOICE.fullmatch(_normalized(question))
                query = invoice[1].upper() if invoice else "Internet bill"
                result = await read(_SEARCH, query=query, limit=8)
                hits = result["hits"]
                if result["more"] or any(not hit["subject_complete"] for hit in hits):
                    return decline()
                if invoice:
                    # Saved search uses substring matches. The full token must be visible.
                    exact = re.compile(r"(?<![\w-])" + re.escape(query) + r"(?![\w-])", re.I)
                    hits = [hit for hit in hits if exact.search(hit["subject"])]
                if len(hits) != 1:
                    return decline()
                (hit,) = hits
                return Reply("answered", hit["subject"], tuple(calls), (hit["handle"],))
            if allowed == "thread":
                result = await read(_SEARCH, query="Alpha project", limit=8)
                candidates = [item for hit in result["hits"] for item in hit["tasks"]]
            else:
                result = await read(_PENDING, limit=8)
                candidates = result["changes"]
                if allowed == "pending":
                    return Reply(
                        "answered",
                        f"{len(candidates)} pending changes in saved mail.",
                        tuple(calls),
                        tuple(dict.fromkeys(s["handle"] for c in candidates for s in c["sources"])),
                    )
            target = "budget" if "budget" in _words(question) else "slides"
            matches = {r["task"]: r for r in candidates if target in _words(r["title"])}
            if len(matches) != 1:
                return decline()
            handle, row = next(iter(matches.items()))
            data = await read(_EVIDENCE, task=handle, revision=row["revision"])
            if data["coverage"] != "checked" or data["conflict"] or len(data["pending"]) != 1:
                return decline()
            proposal = data["pending"][0]
            citations = tuple(s["handle"] for s in proposal["sources"])
            if not citations:
                return decline()
            change = proposal["date"] or proposal["kind"]
            return Reply(
                "answered",
                f"Saved deadline {data['accepted']}. Proposed change {change}.",
                tuple(calls),
                citations,
            )
        except Exception:
            trace.outcome("failed")
            return Reply("unavailable", "Saved evidence is unavailable.", tuple(calls))
