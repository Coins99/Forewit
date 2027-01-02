"""A separate synthetic receiver. The receipt and effect share a single transaction."""

import sqlite3
from contextlib import closing
from pathlib import Path

from fastapi import FastAPI

from .schema import Envelope, Receipt
from .telemetry import span

_INITIAL = {
    "budget": ("deadline", "2027-01-05", "2027-01-11"),
    "slides": ("status", "open", "completed"),
}


class Tracker:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / "synthetic-tracker.sqlite3"
        if self.path.exists():
            with closing(
                sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
            ) as db:
                if db.execute("PRAGMA application_id").fetchone()[0] != 712711:
                    raise ValueError("Expected a synthetic tracker.")
            return
        self.path.touch(exist_ok=False)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA application_id = 712711")
            db.execute("CREATE TABLE tasks (task TEXT PRIMARY KEY, value TEXT, revision INTEGER)")
            db.execute(
                "CREATE TABLE receipts (destination TEXT, event TEXT, payload TEXT,"
                " PRIMARY KEY(destination, event))"
            )
            db.executemany(
                "INSERT INTO tasks VALUES (?, ?, 1)",
                [(task, values[1]) for task, values in _INITIAL.items()],
            )

    def count(self) -> int:
        with closing(sqlite3.connect(self.path)) as db:
            return int(db.execute("SELECT count(*) FROM receipts").fetchone()[0])

    def value(self, task: str) -> str:
        with closing(sqlite3.connect(self.path)) as db:
            return str(db.execute("SELECT value FROM tasks WHERE task=?", (task,)).fetchone()[0])

    def receive(self, event: Envelope) -> Receipt:
        patch = event.patch
        key = (event.destination, str(event.event_id))
        payload = event.model_dump_json()
        with span("receipt") as trace, closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT payload FROM receipts WHERE destination=? AND event=?", key
            ).fetchone()
            if existing is not None and existing[0] == payload:
                trace.outcome("duplicate")
                return Receipt(event_id=event.event_id, result="duplicate")
            field, old, new = _INITIAL[patch.task]
            if (
                existing is not None
                or patch.field != field
                or {patch.before, patch.after} != {old, new}
                or event.applied_revision != patch.revision + 1
                or db.execute(
                    "UPDATE tasks SET value=?, revision=? WHERE task=? AND value=? AND revision<=?",
                    (patch.after, event.applied_revision, patch.task, patch.before, patch.revision),
                ).rowcount
                != 1
            ):
                trace.outcome("rejected")
                return Receipt(event_id=event.event_id, result="conflict")
            db.execute("INSERT INTO receipts VALUES (?, ?, ?)", (*key, payload))
            return Receipt(event_id=event.event_id, result="accepted")


def tracker_app(tracker: Tracker) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/events")
    def receive(event: Envelope) -> Receipt:
        return tracker.receive(event)

    @app.get("/count")
    def count() -> int:
        return tracker.count()

    return app
