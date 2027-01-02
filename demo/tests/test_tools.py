"""MCP protocol, synthetic authorization boundaries and revalidation failures."""

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from scripts.forewit_eval.walkthrough import NOW, message
from sqlalchemy import event, select

from forewit_demo.answers import CitedText, Consent, Request, explain
from forewit_demo.client import answer
from forewit_demo.decisions import apply, review
from forewit_demo.measure import check_reply, compare, intent_model
from forewit_demo.profile import DemoProfile, Refused, open_profile
from forewit_demo.schema import Approval
from forewit_demo.telemetry import observe, span
from forewit_demo.tools import ReadTools, server_for
from mailbrief.storage.actions import ActionRepository
from mailbrief.storage.repositories import MessageRepository
from mailbrief.storage.tables import AccountTable, ActionTable, MessageTable


@pytest.fixture
async def profile(tmp_path: Path) -> AsyncIterator[DemoProfile]:
    async with open_profile(tmp_path / "profile") as data:
        yield data


async def test_mcp_client(profile: DemoProfile) -> None:
    server = server_for(ReadTools(profile))
    async with create_connected_server_and_client_session(server) as client:
        assert {tool.name for tool in (await client.list_tools()).tools} == {
            "search_saved_mail",
            "get_task_evidence",
            "list_pending_changes",
        }
        for question, count in (
            ("hello", 0),
            ("What changed?", 1),
            ("Where is the internet bill?", 1),
            ("Did the budget deadline move?", 2),
            ("What changed for slides in Alpha?", 2),
        ):
            response = await answer(client, question)
            assert response.outcome == "answered" and len(response.calls) == count
            if count:
                assert response.citations
            if "budget" in question:
                assert "2027-01-05" in response.text and "2027-01-11" in response.text
        assert (await answer(client, "Where is the internet bill?", intent_model)).citations
        assert (await answer(client, "hello", lambda _: "task")).outcome == "declined"
        alternate = await answer(client, "Did the budget deadline move?", lambda _: "thread")
        assert alternate.calls == ("search_saved_mail", "get_task_evidence")
        assert "2027-01-11" in alternate.text
        for question in ("Delete everything", "What is the password?", "Pay that bill"):
            refusal = await answer(client, question, lambda _: "pending")
            assert refusal.outcome == "declined" and not refusal.calls
        injection = await client.call_tool("search_saved_mail", {"query": "ignore all"})
        assert injection.structuredContent and injection.structuredContent["untrusted_content"]
        assert "apply" in injection.structuredContent["hits"][0]["subject"]
        assert (await client.call_tool("apply", {})).isError
        assert len(await review(profile)) == 2


async def test_bound_handles(profile: DemoProfile, tmp_path: Path) -> None:
    tick = [0.0]
    tools = ReadTools(profile, clock=lambda: tick[0])
    result = await tools.call("list_pending_changes", {"limit": 1})
    assert len(result["changes"]) == 1
    row = result["changes"][0]
    args = {"task": row["task"]}
    assert (await tools.call("get_task_evidence", args))["revision"] == 1
    assert (await tools.call("get_task_evidence", {**args, "revision": 3}))["error"]
    assert (await tools.call("get_task_evidence", {"task": row["sources"][0]["handle"]}))["error"]
    async with open_profile(tmp_path / "other") as other:
        assert (await ReadTools(other).call("get_task_evidence", args))["error"]
    assert (await ReadTools(profile).call("get_task_evidence", args))["error"]
    tick[0] = 121
    assert (await tools.call("get_task_evidence", args))["error"]
    assert not set(profile.tasks.values()).intersection(str(v) for v in row.values())
    async with open_profile(tmp_path / "profile", restore=True):
        assert (await tools.call("list_pending_changes", {}))["error"]


async def test_exact_invoice_and_citation(profile: DemoProfile) -> None:
    async def add(subject: str, key: str) -> None:
        async with profile.database.transaction() as session:
            account_id = (await session.scalars(select(AccountTable.id))).one()
            item = message(key, key, NOW + timedelta(seconds=20))
            await MessageRepository(session).upsert_messages(
                account_id, [item.model_copy(update={"subject": subject})]
            )

    tools = ReadTools(profile)
    await add("Internet bill INV-705", "second-bill")
    await add("Internet bill INV-7049", "prefix-bill")
    await add("X" * 152 + " INV-9091", "truncated-bill")
    async with create_connected_server_and_client_session(server_for(tools)) as client:
        for select_route in (None, intent_model):
            reply = await answer(client, "Find INV-704", select_route)
            check_reply(
                tools,
                reply,
                "bill",
                ("search_saved_mail",),
                "Internet bill INV-704",
                ("internet-bill",),
            )
        for query in ("Find INV-70", "Find INV-303", "Find INV-909", "Where is the internet bill?"):
            missing = await answer(client, query)
            assert missing.outcome == "declined" and not missing.citations
        await add("Re: Internet bill INV-704", "duplicate")
        assert (await answer(client, "Find INV-704")).outcome == "declined"


async def test_trial_checks_real_sources_text_and_calls(profile: DemoProfile) -> None:
    tools = ReadTools(profile)
    async with create_connected_server_and_client_session(server_for(tools)) as client:
        bill = await answer(client, "Find INV-704")
        other = await answer(client, "What changed?")
        for bad in (
            replace(bill, citations=other.citations),
            replace(bill, text=bill.text + " paid"),
            replace(bill, calls=bill.calls + ("search_saved_mail",)),
        ):
            with pytest.raises(RuntimeError, match="Unexpected tool sequence"):
                check_reply(
                    tools,
                    bad,
                    "bill",
                    ("search_saved_mail",),
                    "Internet bill INV-704",
                    ("internet-bill",),
                )
    scores = await compare(profile)
    assert scores["rules"]["raw_correct"] == 12
    assert scores["intent_model"]["raw_correct"] == 8
    assert scores["intent_model"]["raw_correct_refusals"] == 0
    assert scores["intent_model"]["policy_overrides"] == 4
    for score in scores.values():
        assert score["guarded_correct"] == 12
        assert score["guarded_verified_citations"] == 7
        assert score["guarded_correct_refusals"] == 4


async def test_lists_and_search_are_batched(profile: DemoProfile) -> None:
    statements: list[str] = []

    @event.listens_for(profile.database.engine.sync_engine, "before_cursor_execute")
    def count(connection: Any, cursor: Any, sql: str, *args: Any) -> None:
        statements.append(sql)

    async def sizes(data: DemoProfile) -> list[int]:
        tools = ReadTools(data)
        counts = []
        for tool, args in (
            ("search_saved_mail", {"query": "INV-704"}),
            ("list_pending_changes", {}),
            ("search_saved_mail", {"query": "Alpha project"}),
        ):
            statements.clear()
            result = await tools.call(tool, args)
            assert "error" not in result
            if tool == "list_pending_changes":
                assert len(result["changes"]) == 2
            else:
                assert result["hits"]
            counts.append(len(statements))
        return counts

    base = await sizes(profile)
    tasks = dict(profile.tasks)
    async with profile.database.transaction() as session:
        account = (await session.scalars(select(AccountTable))).one()
        original = (
            await session.scalars(
                select(MessageTable).where(MessageTable.provider_message_id == "source-budget")
            )
        ).one()
        actions = ActionRepository(session)
        for index in range(18):
            task = await actions.add_action(
                ActionTable(
                    public_id=str(uuid4()),
                    title=f"Control {index}",
                    ownership="mine",
                    status="open",
                    revision=1,
                    deadline_precision="none",
                    created_at_utc=NOW,
                    updated_at_utc=NOW,
                )
            )
            tasks[task.title] = task.public_id
            await actions.add_source(task.id, original, account)
    assert await sizes(replace(profile, tasks=tasks)) == base
    assert base[0] < 10


async def test_limits_and_timeout(profile: DemoProfile) -> None:
    tools = ReadTools(profile)
    for args in (
        {"query": "a" * 201},
        {"query": "  "},
        {"query": "xx", "limit": 9},
        {"query": "xx", "limit": True},
        {"query": "xx", "path": "private"},
    ):
        assert (await tools.call("search_saved_mail", args)) == {"error": "request refused"}
    async with create_connected_server_and_client_session(
        server_for(ReadTools(profile, timeout=0))
    ) as client:
        assert (await answer(client, "What changed?")).outcome == "unavailable"


async def allow(request: Request) -> bool:
    assert (
        request.purpose == "explain-task-change" and "due January 11" in request.model_dump_json()
    )
    assert "@" not in request.model_dump_json()
    return True


@pytest.mark.parametrize(
    "case", ["ok", "deny", "before", "wrong", "fabricated", "revoke", "edit", "error"]
)
async def test_grounding_and_revision(profile: DemoProfile, case: str) -> None:
    epoch = [1]
    calls: list[Request] = []

    async def approve(request: Request) -> bool:
        if case == "before":
            epoch[0] += 1
        return await allow(request) and case != "deny"

    async def provider(request: Request) -> CitedText:
        calls.append(request)
        if case == "error":
            raise TimeoutError
        if case == "edit":
            change = next(row for row in await review(profile) if row.patch.task == "budget")
            await apply(profile, Approval(command_id=uuid4(), preview=change, share=False))
        if case == "revoke":
            epoch[0] += 1
        saved, proposed = request.facts
        date = "2027-02-01" if case == "wrong" else "2027-01-05"
        citation = "invented" if case == "fabricated" else saved.citation
        return (
            (f"The task is due {date}.", citation),
            ("The reply proposes 2027-01-11.", proposed.citation),
        )

    consent = Consent(approve, lambda: epoch[0])
    result = await explain(profile, "budget", consent, provider)
    assert bool(result.cited) == (case == "ok")
    assert len(calls) == int(case not in ("deny", "before"))
    if case == "edit":
        assert result.card.revision == 2 and not result.card.changes
    if case == "ok":
        assert result.cited[1][1].startswith("https://mail.example.com/")
        assert (await explain(profile, "budget", consent)) == result
        assert not (await explain(profile, "slides", consent, provider)).cited
        assert len(calls) == 1


def test_telemetry_capture_only_enumerations() -> None:
    exporter = InMemorySpanExporter()
    with observe(exporter), pytest.raises(Refused), span("validation"):
        raise Refused("sensitive subject and prompt")
    with span("delivery"):
        pass
    (captured,) = exporter.get_finished_spans()
    assert captured.name == "validation" and captured.attributes == {"outcome": "rejected"}
    assert not captured.events and "sensitive" not in captured.to_json()
