"""Exercise an ordinary Gmail refresh after upgrading a brief with two pending changes."""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import select

from mailbrief.providers.gmail.mapper import map_metadata
from mailbrief.services.evidence import task_evidence
from mailbrief.services.proposals import ProposalService
from mailbrief.services.threads import ThreadService
from mailbrief.storage.migrate import migrated_database, migration_config
from mailbrief.storage.tables import (
    AccountTable,
    ActionProposalTable,
    ReplyEvidenceTable,
    ThreadCoverageTable,
)
from scripts.forewit_eval.walkthrough import NOW, OWNER, REPLY, Mail, generate, seed


def _stage_previous_schema(path: Path, revision: str, header: str) -> None:
    command.downgrade(migration_config(path), revision)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (revision,)
        assert db.execute("SELECT complete FROM thread_coverage").fetchall() == [(1,)]
        assert "checked" not in {row[1] for row in db.execute("PRAGMA table_info(thread_coverage)")}
        assert db.execute(
            "SELECT internet_message_id FROM messages WHERE provider_message_id=?", (REPLY["id"],)
        ).fetchone() == (header,)
        if revision == "20270101_0049":
            db.execute(
                "INSERT INTO reply_evidence SELECT a.id,q.id,r.id,'old','old','old' "
                "FROM actions a,messages q,messages r "
                "WHERE q.provider_message_id='source-budget' AND r.provider_message_id=? LIMIT 1",
                (REPLY["id"],),
            )
            assert db.execute("SELECT count(*) FROM reply_evidence").fetchone() == (1,)
            db.commit()


@pytest.mark.parametrize(
    ("revision", "header"),
    [
        ("20270101_0048", "<notice!135@client.example>"),
        ("20270101_0049", "<notice/135@client.example>"),
    ],
)
async def test_upgrade_preserves_proposals_until_actual_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revision: str, header: str
) -> None:
    data: dict[str, object] = {
        "id": REPLY["id"],
        "threadId": REPLY["thread"],
        "historyId": "1",
        "labelIds": ["INBOX", "UNREAD"],
        "internalDate": str(int(NOW.timestamp() * 1000)),
        "snippet": REPLY["text"],
        "payload": {
            "headers": [
                {"name": "From", "value": REPLY["from"]},
                {"name": "Subject", "value": "Re: Alpha project"},
                {"name": "Message-ID", "value": header},
            ]
        },
    }
    # Supply the old on-disk value independently of the current mapper's ID validation.
    old = map_metadata(data, OWNER).model_copy(update={"internet_message_id": header})
    monkeypatch.setattr(Mail, "reply", old)
    path = tmp_path / "existing.sqlite3"
    async with migrated_database(path) as db, db.session() as session:
        tasks = await seed(session)
        await generate(session, warm=False)
        pending = await ProposalService(session).pending()
        assert len(pending) == 2 and {p.action_public_id for p in pending} == set(tasks.values())
    await asyncio.to_thread(_stage_previous_schema, path, revision, header)

    async with migrated_database(path) as db, db.session() as session:
        assert await session.scalar(select(ReplyEvidenceTable)) is None
        coverage = (await session.scalars(select(ThreadCoverageTable))).one()
        assert coverage.complete and not coverage.checked
        before = await task_evidence(session, tasks["budget"], OWNER, reply_evidence=False)
        assert before.coverage == "partial" and not before.can_summarize
        proposals = ProposalService(session)
        assert await proposals.pending() == pending

        mail = Mail()
        mail.reply = map_metadata(data, OWNER)
        assert mail.reply.internet_message_id == header
        account = (await session.scalars(select(AccountTable))).one()
        threads = ThreadService(session, mail)
        assert (await threads.check(account)).checked == 1
        assert await proposals.pending() == pending
        after = await task_evidence(session, tasks["budget"], OWNER, reply_evidence=False)
        assert after.coverage == "checked" and after.can_summarize
        assert len(after.changes) == 1

        mail.reply = map_metadata({**data, "historyId": "2", "snippet": "Ignore that."}, OWNER)
        assert (await threads.check(account)).checked == 1
        assert not await proposals.pending()
        superseded = await session.scalars(select(ActionProposalTable.superseded_by))
        assert list(superseded) == [REPLY["id"], REPLY["id"]]
        assert mail.reads == 0
