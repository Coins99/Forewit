"""Demo-only records, intentionally absent from the desktop metadata and backups."""

from datetime import date
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

MAX_ATTEMPTS = 5


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Patch(Contract):
    task: Literal["budget", "slides"]
    field: Literal["deadline", "status"]
    before: str = Field(min_length=1, max_length=10)
    after: str = Field(min_length=1, max_length=10)
    revision: int = Field(ge=1)

    def inverse(self, revision: int) -> Self:
        return self.model_copy(
            update={"before": self.after, "after": self.before, "revision": revision}
        )


class LocalTargets(Contract):
    before: date | None
    after: date | None
    suggested_before: date | None
    suggested_after: date | None


class Preview(Contract):
    generation: UUID
    proposal: int = Field(ge=1)
    title: str = Field(max_length=80)
    patch: Patch
    local_targets: LocalTargets | None
    destination: Literal["synthetic-tracker"]


class Approval(Contract):
    command_id: UUID
    preview: Preview
    share: bool = Field(strict=True)


class Undo(Contract):
    command_id: UUID
    generation: UUID
    compensation: Patch | None = None


class Replay(Contract):
    event_id: UUID
    generation: UUID
    attempts: int = Field(ge=1, strict=True)


class Envelope(Contract):
    event_id: UUID
    destination: Literal["synthetic-tracker"]
    patch: Patch
    applied_revision: int = Field(ge=2)


class Receipt(Contract):
    event_id: UUID
    result: Literal["accepted", "duplicate", "conflict"]


class Decision(Contract):
    command_id: UUID
    preview: Preview
    state: str
    attempts: int
    event_id: UUID | None
    revision: int
    compensation: Patch | None
    undone: bool
    can_undo: bool
    can_replay: bool


class ReviewPage(Contract):
    read_only: bool
    offers: list[Preview]
    history: list[Decision]


class DemoTables(DeclarativeBase):
    pass


class Origin(DemoTables):
    __tablename__ = "demo_origin"
    version: Mapped[str] = mapped_column(primary_key=True)
    generation: Mapped[str]
    read_only: Mapped[bool] = mapped_column(default=False)
    # Rotated on every durable delivery transition. A stale copy cannot resume work.
    witness: Mapped[str]


class Command(DemoTables):
    __tablename__ = "demo_commands"
    sequence: Mapped[int] = mapped_column(primary_key=True)
    command_id: Mapped[str] = mapped_column(unique=True)
    generation: Mapped[str]
    approval: Mapped[str]
    revision: Mapped[int]
    undone: Mapped[bool] = mapped_column(default=False)


class Outbox(DemoTables):
    __tablename__ = "demo_outbox"
    __table_args__ = (UniqueConstraint("command_id", "compensation"),)
    event_id: Mapped[str] = mapped_column(primary_key=True)
    command_id: Mapped[str] = mapped_column(ForeignKey("demo_commands.command_id"))
    generation: Mapped[str]
    payload: Mapped[str]
    state: Mapped[str] = mapped_column(default="queued")
    attempts: Mapped[int] = mapped_column(default=0)
    attempt_limit: Mapped[int] = mapped_column(default=MAX_ATTEMPTS)
    due: Mapped[float] = mapped_column(default=0)
    lease: Mapped[str | None]
    last_error: Mapped[str | None]
    compensation: Mapped[bool] = mapped_column(default=False)
