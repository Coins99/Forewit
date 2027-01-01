"""Replay the frozen TWO search comparison on disposable SQLite stores.

Run `python -m scripts.forewit_eval.frozen_retrieval` in the development
environment. --details adds the ordered synthetic source IDs per query.
The search services receive only each query and the scoped mail projection.
"""

import argparse
import asyncio
import hashlib
import json
import random
import sqlite3
import tomllib
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.messages import AccountIdentity, EmailContact, ProviderKind
from mailbrief.domain.search import SearchHit, SearchKind, query_terms
from mailbrief.ports.related import MailScope
from mailbrief.services.search import SearchService
from mailbrief.storage.database import Database
from mailbrief.storage.related import MemoryRelatedMail
from mailbrief.storage.repositories import AccountRepository, MessageRepository
from scripts.forewit_eval.forewit_retrieval_eval import GROUPS, read_fixtures
from tests.factories import make_message

HERE = Path(__file__).resolve().parent
FROZEN = HERE / "frozen"
OWNER = "reader@synthetic.invalid"
SCOPE = MailScope("two-frozen-v1", OWNER, OWNER)
type Row = dict[str, Any]
type Rankings = dict[str, dict[str, list[str]]]


def _read(name: str) -> list[Row]:
    return [json.loads(line) for line in (FROZEN / name).read_text(encoding="utf-8").splitlines()]


def load() -> tuple[list[Row], dict[str, str], dict[str, Row]]:
    """Verify the reviewed inputs, harness, protocol and split before scoring."""
    lock = tomllib.loads((FROZEN / "manifest.toml").read_text(encoding="utf-8"))
    for name, expected in lock["sha256"].items():
        data = (HERE / name).read_bytes().replace(b"\r\n", b"\n")
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"Frozen input changed: {name}")
    protocol = tomllib.loads((HERE / "retrieval.toml").read_text(encoding="utf-8"))
    development = read_fixtures()
    cutoff = datetime.fromisoformat(protocol["splits"]["cutoff"])
    messages = _read("messages.jsonl")
    sources = {m["id"]: m["thread"] for m in messages}
    queries = {r["query_id"]: r["query"] for r in _read("queries.jsonl")}
    labels = {r["query_id"]: r for r in _read("labels.jsonl")}
    assert len(sources) == len(messages) == 104
    assert len(set(sources.values())) == 100
    assert len(set(queries.values())) == len(queries) == 100 and labels.keys() == queries.keys()
    assert Counter(row["primary_slice"] for row in labels.values()) == protocol["queries"]
    assert not set(queries.values()).intersection(q for group in GROUPS.values() for _, q in group)
    assert {m["sender_address"] for m in messages}.isdisjoint(
        d["sender_address"] for d in development
    )
    assert sources.keys().isdisjoint(d["key"] for d in development)
    assert {m["preview"] for m in messages}.isdisjoint(
        " ".join(" ".join(d["body_lines"]).split()) for d in development
    )
    assert all(datetime.fromisoformat(m["received_utc"]) >= cutoff for m in messages)
    assert all(query_terms(q) == tuple(q.split()) for q in queries.values())
    for row in labels.values():
        groups = row["accepted_source_sets"]
        grades = row["grades"]
        assert (not groups) == (row["primary_slice"] == "no_answer")
        assert set(grades) <= sources.keys() and set(grades.values()) <= {0, 1, 2}
        assert {key for g in groups for key in g} == {k for k, v in grades.items() if v}
        assert row["tags"]["multiple_sources"] == any(len(g) > 1 for g in groups)
        assert row["tags"]["distractors"] == (0 in grades.values())
        for group in groups:
            assert group and all(sources[k] == row["thread_cluster"] for k in group)
            assert all(grades[k] == (1 if len(group) > 1 else 2) for k in group)
    return messages, queries, labels


async def replay(
    session: AsyncSession, path: Path, messages: list[Row], queries: dict[str, str], chars: int
) -> Rankings:
    """Same ranked service as the desktop, with a 20-row diagnostic depth."""
    account = await AccountRepository(session).upsert(
        AccountIdentity(provider=ProviderKind.GMAIL, provider_account_id=OWNER, email_address=OWNER)
    )
    mail = [
        make_message(
            provider=ProviderKind.GMAIL,
            provider_account_id=OWNER,
            provider_message_id=m["id"],
            conversation_id=m["thread"],
            internet_message_id=f"<{m['id']}@synthetic.invalid>",
            sender=EmailContact(name=m["sender"], address=m["sender_address"]),
            subject=m["subject"],
            received_at_utc=datetime.fromisoformat(m["received_utc"]),
            body_preview=m["preview"][:chars],
        )
        for m in messages
    ]
    await MessageRepository(session).upsert_messages(account.id, mail)
    await session.commit()
    search = SearchService(session)

    async def find(query: str, related: bool) -> tuple[SearchHit, ...]:
        result = await search.search(
            query,
            account_email=OWNER,
            provider_account_id=OWNER,
            related=related,
            related_row_limit=10_000,
            limit=20,
        )
        assert result.related_available
        return tuple(h for h in result.hits if h.kind is SearchKind.MAIL)

    worker = MemoryRelatedMail(path, SCOPE.dataset)
    ranks: Rankings = {}
    try:
        for key, query in queries.items():
            exact = await find(query, False)
            results = {
                "exact": exact,
                "overlap": await find(query, True),
                "exact_then_bm25": await worker.supplement(SCOPE, query, exact, 20),
            }
            ranks[key] = {}
            for method, hits in results.items():
                assert hits[: len(exact)] == exact, (key, method, "lost exact prefix")
                assert all(h.provider_account_id == OWNER and h.message_id for h in hits)
                ids = [h.message_id for h in hits if h.message_id]
                assert len(ids) == len(set(ids))
                ranks[key][method] = ids
    finally:
        await worker.close()
    return ranks


def _interval(differences: dict[str, list[int]]) -> list[float]:
    """Paired 95% percentile interval on the Hit@5 difference, in percentage points."""
    rng = random.Random(217)
    groups = list(differences.values())
    samples = []
    for _ in range(2000):
        values = [v for group in rng.choices(groups, k=len(groups)) for v in group]
        samples.append(100 * sum(values) / len(values))
    samples.sort()
    return [round(samples[i], 2) for i in (49, 1949)]


def summarize(ranks: Rankings, labels: dict[str, Row], method: str) -> Row:
    """Grade against accepted sources only after both product searches finish."""
    totals: Counter[str] = Counter()
    slices: dict[str, Counter[str]] = defaultdict(Counter)
    differences: dict[str, list[int]] = defaultdict(list)
    for key, row in labels.items():
        ids = ranks[key][method]
        groups = row["accepted_source_sets"]
        target = {source for group in groups for source in group}
        if not target:
            totals["empty_queries"] += 1
            totals["empty_with_results"] += int(bool(ids))
            continue
        hit = int(bool(target.intersection(ids[:5])))
        diff = hit - int(bool(target.intersection(ranks[key]["exact"][:5])))
        differences[row["thread_cluster"]].append(diff)
        totals["wins"] += int(diff > 0)
        totals["losses"] += int(diff < 0)
        totals["sources_returned"] += len(target.intersection(ids))
        totals["sources"] += len(target)
        totals["all_required_at_20"] += int(any(set(group) <= set(ids) for group in groups))
        tags = row["tags"]
        for counts in (
            totals,
            slices[row["primary_slice"]],
            slices[tags["language"]],
            slices["distractors" if tags["distractors"] else "no_distractors"],
            slices["multiple" if tags["multiple_sources"] else "single"],
        ):
            counts["queries"] += 1
            counts["top_1"] += int(bool(target.intersection(ids[:1])))
            counts["hit_at_5"] += hit
    return {**totals, "paired_delta_pp_95": _interval(differences), "slices": slices}


async def main(details: bool) -> None:
    messages, queries, labels = load()
    for chars in (80, 160):
        with TemporaryDirectory(prefix="two-search-") as folder:
            path = Path(folder) / "frozen.sqlite3"
            database = Database.from_path(path)
            try:
                await database.create_schema_for_tests()
                async with database.session() as session:
                    ranks = await replay(session, path, messages, queries, chars)
            finally:
                await database.dispose()
        report: Row = {"chars": chars, "sqlite": sqlite3.sqlite_version}
        for method in next(iter(ranks.values())):
            report[method] = summarize(ranks, labels, method)
        if details:
            report["ranks"] = ranks
        print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--details", action="store_true")
    asyncio.run(main(parser.parse_args().details))
