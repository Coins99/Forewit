"""Offline lexical diagnostics adapted from the original 40-query development seed.

Run with `python scripts/forewit_eval/forewit_retrieval_eval.py --chars 160`.
Use the project's environment. Only synthetic input is accepted. The query authors
saw these 60 fixtures. None of them count as independent evaluation examples.
Original seed SHA-256 is c66ee7016b75df836fc32533556d313eedc40a460696136562c6a15cda3bc748.
"""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT / "src"))

from mailbrief.domain.search import query_terms  # noqa: E402

GROUPS = {
    "Literal": [
        ("m08", "INV-2207"),
        ("h01", "CL-30981"),
        ("m11", "PP-77120-CA"),
        ("m14", "A-5531"),
        ("m09", "Dana Osei"),
        ("m04", "Priya Workday"),
        ("h05", "Ginza pharmacy"),
        ("m05", "Elm St"),
        ("m12", "Q4 slides"),
        ("h03", "Mei contracts"),
    ],
    "Fragments": [
        ("m08", "Brightl"),
        ("m05", "Elmwo"),
        ("m11", "77120"),
        ("m09", "retr"),
        ("h01", "sakur"),
        ("m04", "compens"),
        ("h10", "immigr"),
        ("m12", "morg sli"),
        ("m18", "町内会費"),
        ("dev28", "申請書"),
    ],
    "Mixed words": [
        ("m09", "Dana code review"),
        ("h01", "insurance repair estimate"),
        ("dev02", "course upload deadline"),
        ("m04", "salary increase letter"),
        ("m07", "rescheduled design review"),
        ("m13", "Alex cancelled meeting"),
        ("h09", "cancelled Saturday lunch"),
        ("m16", "Toronto recruiting call"),
        ("h10", "passport appointment immigration"),
        ("h04", "report extension"),
    ],
    "Paraphrases": [
        ("m05", "apartment contract extension"),
        ("m08", "broadband bill"),
        ("m09", "peer assessment of patch"),
        ("m13", "scrapped individual meeting"),
        ("h01", "insurance paperwork"),
        ("m04", "pay raise"),
        ("dev12", "pick up fixed gadget"),
        ("m15", "weekend trail walk"),
        ("h06", "split lodging costs"),
        ("m11", "book shipment arrived"),
    ],
}


def read_fixtures(repo: Path = ROOT) -> list[dict[str, Any]]:
    rows = []
    for name in ("overnight-20", "dev-30", "holdout-10"):
        path = repo / "scripts" / "local_ai" / f"{name}.json"
        fixture = json.loads(path.read_text(encoding="utf-8"))
        if fixture["name"] != name:
            raise ValueError(f"Unexpected fixture in {path}")
        rows.extend(fixture["messages"])
    ids = {m["key"] for m in rows}
    targets = {k for group in GROUPS.values() for k, _ in group}
    if len(ids) != len(rows) or not targets <= ids:
        raise ValueError("Fixture IDs have changed. Review queries and targets first.")
    return rows


def projection(chars: int) -> list[tuple[str, ...]]:
    rows = read_fixtures()
    if len(rows) != 60 or chars < 0:
        raise ValueError("Inspect the development fixtures and preview length.")
    return [
        (
            m["key"],
            m["received_utc"],
            m["subject"],
            m["sender_name"] or "",
            m["sender_address"],
            " ".join(" ".join(m["body_lines"]).split())[:chars],
        )
        for m in rows
    ]


def prepare(db: sqlite3.Connection, chars: int) -> bool:
    db.execute(
        "CREATE TABLE mail(id TEXT, received TEXT, subject TEXT, sender TEXT, "
        "address TEXT, preview TEXT)"
    )
    db.executemany("INSERT INTO mail VALUES(?,?,?,?,?,?)", projection(chars))
    try:
        db.execute(
            "CREATE VIRTUAL TABLE ft USING fts5(id UNINDEXED,subject,sender,address,preview)"
        )
    except sqlite3.OperationalError as exc:
        if "no such module: fts5" not in str(exc):
            raise
        return False
    db.execute("INSERT INTO ft SELECT id,subject,sender,address,preview FROM mail ORDER BY rowid")
    return True


def ranks(db: sqlite3.Connection, query: str, *, fts: bool) -> dict[str, list[str]]:
    terms = query_terms(query)
    if not terms:
        return {}
    columns = ("subject", "sender", "address", "preview")

    def score(fields: tuple[str, ...]) -> tuple[str, list[str]]:
        params = []
        checks = " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in fields)
        for word in terms:
            escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.extend(["%" + escaped + "%"] * len(fields))
        return " + ".join([f"CASE WHEN {checks} THEN 1 ELSE 0 END"] * len(terms)), params

    total, params = score(columns)
    strong, more = score(columns[:2])
    sql = f"""WITH scored AS (
        SELECT id,received,rowid AS rid, {total} AS n, {strong} AS strong FROM mail
        ) SELECT id,n FROM scored WHERE n>0
          ORDER BY n DESC,CASE WHEN n < ? THEN strong ELSE 0 END DESC,received DESC,rid DESC"""
    rows = db.execute(sql, [*params, *more, len(terms)]).fetchall()
    exact = [key for key, n in rows if n == len(terms)]
    result = {"exact": exact, "overlap": [key for key, _ in rows]}
    if fts:
        match = " OR ".join('"' + word.replace('"', '""') + '"' for word in terms)
        bm25 = [
            r[0]
            for r in db.execute(
                "SELECT id FROM ft WHERE ft MATCH ? ORDER BY bm25(ft,0,4,2,2,1),rowid", (match,)
            )
        ]
        result["bm25"] = bm25
        result["exact_bm25"] = list(dict.fromkeys(exact + bm25))
    return result


def report(chars: int, *, details: bool = False) -> dict[str, Any]:
    with closing(sqlite3.connect(":memory:")) as db:
        fts = prepare(db, chars)
        cases: list[dict[str, Any]] = []
        for group, pairs in GROUPS.items():
            for i, (target, query) in enumerate(pairs):
                values = ranks(db, query, fts=fts)
                exact = values["exact"]
                if values["overlap"][: len(exact)] != exact:
                    raise ValueError("One or more exact matches moved.")
                cases.append(
                    {
                        "group": group,
                        "index": i,
                        "ranks": {
                            name: hits.index(target) + 1 if target in hits else None
                            for name, hits in values.items()
                        },
                    }
                )
        methods = {}
        for name in cases[0]["ranks"]:
            positions = [row["ranks"][name] for row in cases]
            methods[name] = {
                "top1": positions.count(1),
                "hit5": sum(x is not None and x <= 5 for x in positions),
                "by_group": {
                    g: sum((row["ranks"][name] or 999) <= 5 for row in cases if row["group"] == g)
                    for g in GROUPS
                },
            }
        result: dict[str, Any] = {
            "sqlite": sqlite3.sqlite_version,
            "messages": 60,
            "queries": len(cases),
            "preview_chars": chars,
            "fts5": fts,
            "methods": methods,
        }
        if details:
            result["paired"] = cases
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chars", type=int, default=160)
    parser.add_argument("--details", action="store_true", help="Include paired ranks by case")
    args = parser.parse_args()
    print(json.dumps(report(args.chars, details=args.details), indent=2))
