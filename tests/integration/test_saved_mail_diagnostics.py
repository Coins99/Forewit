"""Synthetic product-path comparisons. No owner mail or optional packages are needed."""

import asyncio
import hashlib
import sqlite3
import tomllib
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.messages import AccountIdentity, EmailContact, ProviderKind
from mailbrief.domain.search import SearchHit, SearchKind
from mailbrief.ports.related import MailScope, RelatedMail
from mailbrief.services.search import SearchService
from mailbrief.storage.related import MemoryRelatedMail
from mailbrief.storage.repositories import AccountRepository, MessageRepository
from scripts.forewit_eval.forewit_retrieval_eval import GROUPS, ROOT, prepare, projection, ranks
from tests.factories import make_message

OWNER = "owner@example.com"
SCOPE = MailScope("development", OWNER, OWNER)


async def populate(session: AsyncSession, chars: int, owner: str = OWNER) -> int:
    account = await AccountRepository(session).upsert(
        AccountIdentity(provider=ProviderKind.GMAIL, provider_account_id=owner, email_address=owner)
    )
    messages = [
        make_message(
            provider=ProviderKind.GMAIL,
            provider_account_id=owner,
            provider_message_id=key,
            received_at_utc=datetime.fromisoformat(when),
            subject=subject,
            sender=EmailContact(name=name or None, address=address),
            body_preview=preview,
        )
        for key, when, subject, name, address, preview in projection(chars)
    ]
    await MessageRepository(session).upsert_messages(account.id, messages)
    await session.commit()
    return account.id


async def mail(
    session: AsyncSession, query: str, *, related: bool = False
) -> tuple[SearchHit, ...]:
    result = await SearchService(session).search(
        query, account_email=OWNER, provider_account_id=OWNER, related=related, limit=8
    )
    return tuple(hit for hit in result.hits if hit.kind is SearchKind.MAIL)


@pytest.mark.parametrize(
    ("chars", "like", "overlap", "bm25"), [(80, 17, 29, 27), (160, 20, 32, 30)]
)
async def test_product_preserves_all_exact_results(
    session: AsyncSession, database_path: Path, chars: int, like: int, overlap: int, bm25: int
) -> None:
    await populate(session, chars)
    worker: RelatedMail = MemoryRelatedMail(database_path, SCOPE.dataset)
    totals = [0, 0, 0]
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            available = prepare(db, chars)
            for group in GROUPS.values():
                for target, text in group:
                    baseline = await mail(session, text)
                    partials = await mail(session, text, related=True)
                    supplemented = await worker.supplement(SCOPE, text, baseline, 8)
                    assert partials[: len(baseline)] == baseline
                    assert supplemented[: len(baseline)] == baseline
                    oracle = ranks(db, text, fts=available)
                    for index, (key, product) in enumerate(
                        zip(
                            ("exact", "overlap", "exact_bm25"),
                            (baseline, partials, supplemented),
                            strict=True,
                        )
                    ):
                        keys = [hit.message_id for hit in product]
                        assert keys == oracle.get(key, oracle["exact"])[:8]
                        totals[index] += int(target in keys[:5])
            assert totals == [like, overlap, bm25 if available else like]
    finally:
        await worker.close()


async def test_worker_only_sees_current_committed_metadata(
    session: AsyncSession, database_path: Path
) -> None:
    account_id = await populate(session, 160)
    await populate(session, 160, "elsewhere@example.com")
    worker = MemoryRelatedMail(database_path, SCOPE.dataset)
    query = "gadget zzzy"
    try:
        row = await MessageRepository(session).get_by_provider_message_id(account_id, "m08")
        assert row is not None
        row.subject = "gadget"
        await session.commit()
        other = MailScope("wrong", OWNER, OWNER)
        assert not await worker.supplement(other, query, (), 8)
        assert not await worker.supplement(MailScope("development", "wrong", OWNER), query, (), 8)
        hits = await worker.supplement(SCOPE, query, (), 8)
        if not hits:
            with closing(sqlite3.connect(":memory:")) as db:
                assert not prepare(db, 160)
            return
        assert any(h.message_id == "m08" and h.open for h in hits)
        row.is_in_inbox = False
        assert await worker.supplement(SCOPE, query, (), 8) == hits
        await session.commit()
        archived = await worker.supplement(SCOPE, query, (), 8)
        assert any(h.message_id == "m08" and not h.open for h in archived)
        await session.delete(row)
        await session.commit()
        assert all(h.message_id != "m08" for h in await worker.supplement(SCOPE, query, (), 8))
        stale = asyncio.create_task(worker.supplement(SCOPE, "contracts", (), 8))
        await asyncio.sleep(0)
        worker.invalidate()
        assert await stale == ()
    finally:
        await worker.close()
    literal = await mail(session, "Ginza pharmacy")
    assert literal and await worker.supplement(SCOPE, "Ginza pharmacy", literal, 8) == literal


async def test_unavailable_worker_returns_exact_prefix(
    session: AsyncSession, tmp_path: Path
) -> None:
    await populate(session, 160)
    literal = await mail(session, "Ginza pharmacy")
    worker = MemoryRelatedMail(tmp_path / "absent.db", SCOPE.dataset)
    try:
        assert (
            literal and await worker.supplement(SCOPE, 'Ginza "foo" OR %_', literal, 8) == literal
        )
        assert not (tmp_path / "absent.db").exists()
    finally:
        await worker.close()


def test_the_retrieval_splits_and_development_fixtures_are_pinned() -> None:
    protocol = tomllib.loads(
        (ROOT / "scripts/forewit_eval/retrieval.toml").read_text(encoding="utf-8")
    )
    assert sum(protocol["queries"].values()) == 100
    assert sum(protocol["sequences"].values()) == 50
    assert (
        len({q for group in GROUPS.values() for _, q in group})
        == protocol["splits"]["development_query_count"]
    )
    for name in protocol["splits"]["development_search"]:
        path = ROOT / "scripts/local_ai" / f"{name}.json"
        normalized = path.read_bytes().replace(b"\r\n", b"\n")
        assert hashlib.sha256(normalized).hexdigest() == protocol["sha256"][path.name]


async def test_desktop_expansion_respects_measured_scope_and_leaves_exact_intact(
    session: AsyncSession,
) -> None:
    await populate(session, 160)
    await populate(session, 160, "someone@example.com")
    search = SearchService(session)
    expected = await search.search("Ginza pharmacy", account_email=OWNER)
    blocked = await search.search(
        "Ginza pharmacy", account_email=OWNER, related=True, related_row_limit=59
    )
    assert expected.hits and expected.hits == blocked.hits and not blocked.related_available
    ok = await search.search(
        "Ginza pharmacy", account_email=OWNER, related=True, related_row_limit=60
    )
    assert ok.related_available
    assert all(hit in ok.hits for hit in expected.hits)
