"""Offline search scale diagnostic on generated mail only.

From a checkout with its Python environment installed, set PYTHONPATH=src and
run python scripts/forewit_eval/search_scale.py. Output is JSON Lines. Each
size gets a fresh temporary product database and a separate memory-only FTS5
index. This measures service latency following debounce. No UI, user profile,
credentials, fixtures, network or relevance labels are involved.
"""

import argparse
import asyncio
import ctypes
import json
import math
import platform
import random
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns, process_time_ns

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.search import HITS_PER_KIND, SearchKind, query_terms
from mailbrief.services import search
from mailbrief.storage.database import Database
from mailbrief.storage.tables import MessageTable

SEED = 217
ACCOUNT = "scale@example.invalid"
FIRST = "zephyr launch"
TOPICS = ("budget", "slides", "schedule", "invoice", "contract", "flight", "review", "training")
NAMES = ("Priya", "Riley", "Dae", "Andrei", "Adrian", "Sora", "Jae", "Jules")
VERBS = ("confirm", "cancel", "move", "share", "review", "publish", "close")
QUERIES = (
    FIRST,
    "INV-004321",
    "A_503",
    "50%",
    "contract",
    "Riley",
    "budget review",
    "Sora schedule",
    "invoice publish",
    "Priya receipt",
    "flight gate",
    "training zoom",
    "slides due",
    "send slides Thursday",
    "review coral budget",
    "Sora confirm invoice",
    "revi bud",
    "contr",
    "00432",
    'quote"term',
    "caf\u00e9",
    "\u8ba1\u5212",
    "missing-nimbus",
    "redwood glacier unobtainium",
)


# Process peak so far, including imports, seed generation and earlier sizes.
if sys.platform == "win32":

    def peak_mib() -> float | None:
        # PROCESS_MEMORY_COUNTERS has two DWORDs followed by eight SIZE_T values.
        class Counters(ctypes.Structure):
            _fields_ = [
                ("size", ctypes.c_uint32),
                ("faults", ctypes.c_uint32),
                ("peak", ctypes.c_size_t),
                ("remaining", ctypes.c_size_t * 7),
            ]

        data = Counters()
        data.size = ctypes.sizeof(data)
        if ctypes.windll.psapi.GetProcessMemoryInfo(
            ctypes.c_void_p(-1), ctypes.byref(data), data.size
        ):
            return round(int(data.peak) / 2**20, 2)
        return None
else:
    import resource

    def peak_mib() -> float | None:
        unit = 2**20 if sys.platform == "darwin" else 1024
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / unit, 2)


@dataclass(frozen=True)
class Timing:
    wall: float
    cpu: float


def clock() -> tuple[int, int]:
    return perf_counter_ns(), process_time_ns()


def elapsed(start: tuple[int, int]) -> Timing:
    return Timing((perf_counter_ns() - start[0]) / 1e6, (process_time_ns() - start[1]) / 1e6)


@dataclass
class Sample:
    first: Timing
    warm: list[Timing] = field(default_factory=list)

    def report(self) -> dict[str, float]:
        times = sorted(entry.wall for entry in self.warm)
        return {
            "first_ms": round(self.first.wall, 2),
            "warm_p50_ms": round(median(times), 2),
            "warm_p95_ms": round(times[math.ceil(0.95 * len(times)) - 1], 2),
            "warm_cpu_ms": round(sum(entry.cpu for entry in self.warm), 2),
        }


def rows(size: int) -> Iterator[tuple[object, ...]]:
    rng = random.Random(SEED)
    day = datetime(2026, 1, 1, tzinfo=UTC)
    for row in range(1, size + 2):
        sender = rng.choice(NAMES)
        topic = rng.choice(TOPICS)
        project = rng.choice(("coral", "granite", "birch", "marble", "maple"))
        subject = f"{project} {topic} INV-{row:06d}"
        # Both accounts contain the cold-start target, with the decoy newest.
        if row >= size:
            subject = "Zephyr launch A_503 50% caf\u00e9 \u8ba1\u5212"
        preview = (
            f"Please {rng.choice(VERBS)} the {topic} for {project} by Thursday. "
            f"Reference {row}. The meeting notes and current calendar are available "
            "in the shared folder. Let the team know if this needs to move."
        )[:160]
        stamp = (day + timedelta(minutes=row)).strftime("%Y-%m-%d %H:%M:%S")
        yield (
            row,
            1 if row <= size else 2,
            str(row),
            subject,
            sender,
            f"{sender.lower()}{row % 100}@example.invalid",
            stamp,
            preview,
            f"https://example.invalid/mail/{row}",
            stamp,
        )


def seed(path: Path, size: int) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executemany(
            "INSERT INTO accounts (provider,provider_account_id,email_address,created_at_utc) "
            "VALUES ('gmail',?,?,'2026-01-01 00:00:00')",
            [(address, address) for address in (ACCOUNT, "decoy@example.invalid")],
        )
        connection.executemany(
            "INSERT INTO messages (id,account_id,provider_message_id,subject,sender_name,"
            "sender_address,received_at_utc,body_preview,web_link,synced_at_utc,"
            "to_recipients_json,rank_reasons_json,importance) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,'[]','[]','normal')",
            rows(size),
        )


def rebuild(path: Path, index: sqlite3.Connection) -> bool:
    """Only four retained fields, in scope. Rowid breaks BM25 ties by receipt order."""
    index.execute("PRAGMA temp_store=MEMORY")
    try:
        index.execute("CREATE VIRTUAL TABLE mail USING fts5(subject,name,address,preview)")
    except sqlite3.OperationalError as exc:
        if "no such module: fts5" in str(exc):
            return False
        raise
    with closing(sqlite3.connect(path)) as source, index:
        index.executemany(
            "INSERT INTO mail(rowid,subject,name,address,preview) VALUES(?,?,?,?,?)",
            source.execute(
                "SELECT id,subject,sender_name,sender_address,body_preview "
                "FROM messages WHERE account_id=1 ORDER BY id"
            ),
        )
    return True


async def product(session: AsyncSession, query: str, *, related: bool) -> tuple[list[int], Timing]:
    start = clock()
    results = await search.SearchService(session).search(
        query, account_email=ACCOUNT, provider_account_id=ACCOUNT, related=related
    )
    ids = [
        int(hit.message_id)
        for hit in results.hits
        if hit.kind == SearchKind.MAIL and hit.message_id is not None
    ]
    return ids, elapsed(start)


async def supplement(
    index: sqlite3.Connection, session: AsyncSession, query: str, exact: list[int]
) -> tuple[list[int], Timing, Timing]:
    """Time MATCH separately, then hydrate only new scoped rows up to the product cap."""
    start = clock()
    expression = " OR ".join('"' + term.replace('"', '""') + '"' for term in query_terms(query))
    matches = index.execute(
        "SELECT rowid FROM mail WHERE mail MATCH ? ORDER BY bm25(mail,4,2,2,1),rowid DESC LIMIT ?",
        (expression, HITS_PER_KIND + 1),
    ).fetchall()
    lookup = elapsed(start)
    additions = [key for (key,) in matches if key not in exact][: HITS_PER_KIND - len(exact)]
    if additions:
        present = await session.scalars(
            select(MessageTable).where(MessageTable.account_id == 1, MessageTable.id.in_(additions))
        )
        if {m.id for m in present} != set(additions):
            raise RuntimeError("FTS scope check failed")
    combined = exact + additions
    if query == FIRST and (not matches or matches[0][0] != exact[0]):
        raise RuntimeError("FTS cold-start target missing")
    return combined, lookup, elapsed(start)


def protected(exact: list[int], other: list[int], size: int) -> None:
    if (
        other[: len(exact)] != exact
        or len(set(other)) != len(other)
        or any(key < 1 or key > size for key in other)
    ):
        raise RuntimeError("Lost exact ordering, duplicate or out-of-scope hit")


async def run(size: int, path: Path, index: sqlite3.Connection) -> dict[str, object]:
    database = Database.from_path(path)
    try:
        await database.create_schema_for_tests()
        seed(path, size)
        async with database.session() as session:
            anchor, first_exact = await product(session, FIRST, related=False)
            first, first_related = await product(session, FIRST, related=True)
            if anchor != [size] or first[:1] != anchor:
                raise RuntimeError("Expected scoped cold-start answer")
            exact = Sample(first_exact)
            related = Sample(first_related)
            literal: list[list[int]] = []
            extra_sql = 0
            for i, query in enumerate(QUERIES):
                # Alternate to avoid systematically giving one path warmer pages.
                if i % 2:
                    others, rt = await product(session, query, related=True)
                    keys, et = await product(session, query, related=False)
                else:
                    keys, et = await product(session, query, related=False)
                    others, rt = await product(session, query, related=True)
                protected(keys, others, size)
                literal.append(keys)
                exact.warm.append(et)
                related.warm.append(rt)
                extra_sql += int(len(others) > len(keys))
            report: dict[str, object] = {
                "rows": size,
                "product_exact": exact.report(),
                "product_related": related.report(),
                "related_added_queries": extra_sql,
                "peak_before_fts_mib": peak_mib(),
            }
            start = clock()
            if not rebuild(path, index):
                return {**report, "fts5_available": False}
            build = elapsed(start)
            _, first_match, first_append = await supplement(index, session, FIRST, anchor)
            lookup = Sample(first_match)
            append = Sample(first_append)
            total = Sample(
                Timing(first_exact.wall + first_append.wall, first_exact.cpu + first_append.cpu)
            )
            extra_fts = 0
            for query, keys, et in zip(QUERIES, literal, exact.warm, strict=True):
                combined, match, added = await supplement(index, session, query, keys)
                protected(keys, combined, size)
                lookup.warm.append(match)
                append.warm.append(added)
                # Sum paired samples. A full exact page requires no supplement.
                cost = added if len(keys) < HITS_PER_KIND else Timing(0, 0)
                total.warm.append(Timing(et.wall + cost.wall, et.cpu + cost.cpu))
                extra_fts += int(len(combined) > len(keys))
            return {
                **report,
                "fts5_available": True,
                "fts_build_ms": round(build.wall, 2),
                "fts_build_cpu_ms": round(build.cpu, 2),
                "fts_lookup": lookup.report(),
                "fts_with_hydration": append.report(),
                "exact_plus_fts_estimate": total.report(),
                "fts_added_queries": extra_fts,
                "peak_process_mib": peak_mib(),
            }
    finally:
        await database.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", nargs="+", type=int, default=[10000, 50000, 100000])
    args = parser.parse_args()
    if any(size < 10 or size > 100000 for size in args.rows):
        parser.error("Use between 10 and 100000 rows")
    print(
        json.dumps(
            {
                "python": platform.python_version(),
                "sqlite": sqlite3.sqlite_version,
                "os": platform.system(),
                "seed": SEED,
                "warm_queries": len(QUERIES),
                "limit": HITS_PER_KIND,
                "debounce_excluded_ms": 200,
                "search_sha256": sha256(Path(search.__file__).read_bytes()).hexdigest(),
            }
        ),
        flush=True,
    )
    for size in args.rows:
        with (
            TemporaryDirectory(prefix="forewit-scale-") as directory,
            closing(sqlite3.connect(":memory:")) as index,
        ):
            print(
                json.dumps(asyncio.run(run(size, Path(directory) / "synthetic.sqlite3", index))),
                flush=True,
            )


if __name__ == "__main__":
    main()
