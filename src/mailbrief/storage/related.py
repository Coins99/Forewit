"""Opt-in offline FTS5 comparison. No index, body or query is written to the owner DB."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from mailbrief.domain.search import SearchHit, SearchKind, query_terms
from mailbrief.ports.related import MailScope

_PROJECTION = 1
type Hits = tuple[SearchHit, ...]
type Stamp = tuple[MailScope, int, int, int, int]


class MemoryRelatedMail:
    """Serialize reads on one dedicated thread. Rebuild on committed writes or a scope change.

    data_version values belong to the same read-only handle for its entire life.
    A new file replaces the reader. Stale results are dropped, including late errors.
    This prototype is never started during ordinary search.
    """

    def __init__(self, path: Path, dataset: str) -> None:
        self._path = path
        self._dataset = dataset
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mail-index")
        self._closed = False
        self._ticket = 0
        self._generation = 0
        self._reader: sqlite3.Connection | None = None
        self._index: sqlite3.Connection | None = None
        self._file: tuple[int, int] | None = None
        self._stamp: Stamp | None = None

    def invalidate(self) -> None:
        """Invalidate on sign-out, restore or a change to the active dataset."""
        self._ticket += 1
        self._generation += 1
        if not self._closed:
            self._executor.submit(self._reset)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._ticket += 1
        try:
            await asyncio.get_running_loop().run_in_executor(self._executor, self._reset)
        finally:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _reset(self) -> None:
        if self._index is not None:
            self._index.close()
            self._index = None
        if self._reader is not None:
            self._reader.close()
            self._reader = None
        self._stamp = None
        self._file = None

    async def supplement(self, scope: MailScope, query: str, exact: Hits, limit: int) -> Hits:
        self._ticket += 1
        ticket = self._ticket
        if scope.dataset != self._dataset or any(
            hit.kind is not SearchKind.MAIL
            or hit.account_email != scope.email
            or hit.provider_account_id != scope.provider_account_id
            for hit in exact
        ):
            return ()
        terms = query_terms(query)
        if self._closed or not terms or len(exact) >= limit:
            return exact
        try:
            extra = await asyncio.get_running_loop().run_in_executor(
                self._executor, self._rank, scope, terms, limit, ticket
            )
        except (sqlite3.Error, OSError, ValueError):
            extra = ()
        if self._ticket != ticket or extra is None:
            return ()
        seen = {hit.message_id for hit in exact}
        return (exact + tuple(hit for hit in extra if hit.message_id not in seen))[:limit]

    def _identity(self) -> tuple[int, int]:
        stat = self._path.stat()
        return stat.st_dev, stat.st_ino

    def _rank(
        self, scope: MailScope, terms: tuple[str, ...], limit: int, ticket: int
    ) -> Hits | None:
        if self._ticket != ticket:
            return ()
        identity = self._identity()
        if identity != self._file or self._reader is None:
            self._reset()
            self._reader = sqlite3.connect(
                self._path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1
            )
            self._file = identity
        reader = self._reader
        reader.set_progress_handler(lambda: int(self._ticket != ticket), 1000)
        version = int(reader.execute("PRAGMA data_version").fetchone()[0])
        owners = reader.execute(
            "SELECT id,provider_account_id FROM accounts WHERE provider='gmail' "
            "AND email_address=? LIMIT 2",
            (scope.email,),
        ).fetchall()
        if len(owners) != 1 or owners[0][1] != scope.provider_account_id:
            self._reset()
            return None
        owner = int(owners[0][0])
        stamp = (scope, owner, version, _PROJECTION, self._generation)
        if stamp != self._stamp or self._index is None:
            if self._index is not None:
                self._index.close()
            self._index = sqlite3.connect(":memory:")
            self._stamp = None
            self._index.execute("PRAGMA temp_store=MEMORY")
            self._index.execute(
                "CREATE VIRTUAL TABLE ft USING "
                "fts5(local_id UNINDEXED,subject,name,address,preview)"
            )
            rows = reader.execute(
                "SELECT id,subject,sender_name,sender_address,body_preview FROM messages "
                "WHERE account_id=? ORDER BY id",
                (owner,),
            )
            with self._index:
                self._index.executemany("INSERT INTO ft VALUES(?,?,?,?,?)", rows)
            self._stamp = stamp
        expression = " OR ".join('"' + word.replace('"', '""') + '"' for word in terms)
        self._index.set_progress_handler(lambda: int(self._ticket != ticket), 1000)
        ranked = self._index.execute(
            "SELECT local_id FROM ft WHERE ft MATCH ? ORDER BY bm25(ft,0,4,2,2,1),rowid LIMIT ?",
            (expression, limit),
        ).fetchall()
        hits = []
        for (key,) in ranked:
            row = reader.execute(
                "SELECT provider_message_id,subject,sender_name,sender_address,web_link,"
                "received_at_utc,is_in_inbox FROM messages WHERE id=? AND account_id=?",
                (key, owner),
            ).fetchone()
            if row is not None:
                received = datetime.fromisoformat(row[5])
                hits.append(
                    SearchHit(
                        kind=SearchKind.MAIL,
                        title=row[1] or "(no subject)",
                        detail=row[2] or row[3],
                        message_id=row[0],
                        web_link=row[4],
                        account_email=scope.email,
                        provider_account_id=scope.provider_account_id,
                        when=received if received.tzinfo else received.replace(tzinfo=UTC),
                        open=bool(row[6]),
                    )
                )
        if (
            self._identity() != identity
            or int(reader.execute("PRAGMA data_version").fetchone()[0]) != version
        ):
            self._reset()
            return None
        return tuple(hits)
