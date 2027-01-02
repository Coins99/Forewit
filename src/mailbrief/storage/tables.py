"""SQLAlchemy table mappings for local MailBrief state."""

from datetime import date, datetime
from typing import TypedDict

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from mailbrief.domain.actions import (
    ESTIMATE_MAX_MINUTES,
    PERSON_MAX_CHARS,
    TAG_MAX_CHARS,
    ActionPriority,
)
from mailbrief.domain.analysis import MAX_ANALYSIS_BATCH, DeadlineFields, DeadlinePrecision
from mailbrief.domain.briefs import AUTO_SEND_LIMIT_MAX
from mailbrief.domain.common import utc_now
from mailbrief.domain.preferences import (
    AI_BODY_CHARS_MAX,
    AI_OUTPUT_TOKENS_MAX,
    AI_OUTPUT_TOKENS_MIN,
    AI_REQUESTS_MAX,
    AI_TIMEOUT_MAX,
    AI_TIMEOUT_MIN,
    LOCAL_MESSAGE_LIMIT_MAX,
    REFRESH_INTERVALS,
    SHORTLIST_LIMIT_MAX,
)
from mailbrief.domain.recurrence import RepeatFrequency
from mailbrief.domain.working_hours import BUFFER_CHOICES
from mailbrief.storage.types import UTCDateTime

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

_PRECISION_CHECK = "deadline_precision IN ('none','unresolved','date','datetime')"
_OWNERSHIP_CHECK = "ownership IN ('mine','waiting_for')"
_DEADLINE_ORIGIN_CHECK = "deadline_origin IS NULL OR deadline_origin IN ('email','owner')"
_DRAFT_KIND_CHECK = "kind IN ('reply','email','note','message')"
_DRAFT_ORIGIN_CHECK = "origin IN ('created','edited','restored','generated')"
_DRAFT_TONE_CHECK = "tone IN ('neutral','warm','formal','direct')"
_DRAFT_LENGTH_CHECK = "length IN ('short','medium','long')"
_DEFAULT_TONE_CHECK = "draft_tone IN ('neutral','warm','formal','direct')"
_DEFAULT_LENGTH_CHECK = "draft_length IN ('short','medium','long')"
_FOLLOW_UP_CHECK = "follow_up_kind IN ('none','new_deadline','cancelled','delivered')"
_PROPOSAL_KIND_CHECK = "kind IN ('new_deadline','cancelled','delivered')"
_PROPOSAL_STATE_CHECK = "state IN ('pending','applied','dismissed')"
_PRIORITY_CHECK = (
    f"priority IS NULL OR priority IN ({', '.join(repr(item.value) for item in ActionPriority)})"
)
_REPEAT_FREQUENCY_CHECK = (
    f"frequency IN ({', '.join(repr(item.value) for item in RepeatFrequency)})"
)
_REFRESH_INTERVAL_CHECK = (
    "refresh_interval_minutes IS NULL OR refresh_interval_minutes IN "
    f"({', '.join(str(minutes) for minutes in REFRESH_INTERVALS)})"
)
_PERSON_LENGTH_CHECK = f"person IS NULL OR length(person) BETWEEN 1 AND {PERSON_MAX_CHARS}"


class Base(DeclarativeBase):
    """Declarative base shared by mappings and Alembic metadata."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class DeadlineColumns:
    """The deadline columns of an analysis, suggestion, action or proposal (DeadlineFields);
    each of those tables also checks ``_PRECISION_CHECK``."""

    deadline_text: Mapped[str | None] = mapped_column(Text)
    deadline_precision: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="none",
        server_default="none",
    )
    deadline_date: Mapped[date | None] = mapped_column(Date)
    deadline_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    deadline_timezone: Mapped[str | None] = mapped_column(String(128))


class DeadlineValues(TypedDict):
    """A row's deadline as DeadlineFields takes it."""

    deadline_text: str | None
    deadline_precision: DeadlinePrecision
    deadline_date: date | None
    deadline_at_utc: datetime | None
    deadline_timezone: str | None


class DeadlineColumnValues(TypedDict):
    """A model's deadline as DeadlineColumns stores it."""

    deadline_text: str | None
    deadline_precision: str
    deadline_date: date | None
    deadline_at_utc: datetime | None
    deadline_timezone: str | None


def deadline_values(row: DeadlineColumns) -> DeadlineValues:
    """The deadline stored on ``row``, for a domain model's constructor."""
    return DeadlineValues(
        deadline_text=row.deadline_text,
        deadline_precision=DeadlinePrecision(row.deadline_precision),
        deadline_date=row.deadline_date,
        deadline_at_utc=row.deadline_at_utc,
        deadline_timezone=row.deadline_timezone,
    )


def deadline_columns(model: DeadlineFields) -> DeadlineColumnValues:
    """``model``'s deadline, for a row's columns."""
    return DeadlineColumnValues(
        deadline_text=model.deadline_text,
        deadline_precision=model.deadline_precision.value,
        deadline_date=model.deadline_date,
        deadline_at_utc=model.deadline_at_utc,
        deadline_timezone=model.deadline_timezone,
    )


class AccountTable(Base):
    """One connected provider account."""

    __tablename__ = "accounts"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "provider_account_id",
            name="uq_accounts_provider_identity",
        ),
        Index("ix_accounts_email_address", "email_address"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_account_id: Mapped[str] = mapped_column(String(255), nullable=False)
    email_address: Mapped[str] = mapped_column(String(320), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(255))
    tenant_id: Mapped[str | None] = mapped_column(String(255))
    account_addresses: Mapped[list[str] | None] = mapped_column(JSON, default=list)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    last_sync_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())


class ThreadCoverageTable(Base):
    """Latest tracked-thread coverage and monotonic change counter, scoped to the account."""

    __tablename__ = "thread_coverage"

    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True
    )
    thread_id: Mapped[str] = mapped_column(String(512), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, default=1)
    complete: Mapped[bool] = mapped_column(Boolean, default=True)
    # A generation created by an ordinary message upsert is not a thread read.
    checked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    retracted_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())


class MessageTable(Base):
    """Normalized provider message metadata; full bodies are never stored."""

    __tablename__ = "messages"
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "provider_message_id",
            name="uq_messages_account_provider_message",
        ),
        Index("ix_messages_account_received", "account_id", "received_at_utc"),
        Index("ix_messages_account_rank", "account_id", "rank_score"),
        Index("ix_messages_account_conversation", "account_id", "conversation_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider_message_id: Mapped[str] = mapped_column(String(512), nullable=False)
    internet_message_id: Mapped[str | None] = mapped_column(String(998))
    conversation_id: Mapped[str | None] = mapped_column(String(512))
    subject: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sender_name: Mapped[str | None] = mapped_column(String(255))
    sender_address: Mapped[str] = mapped_column(String(320), nullable=False)
    to_recipients_json: Mapped[list[dict[str, str | None]]] = mapped_column(
        JSON,
        nullable=False,
        default=list,
    )
    received_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    is_read: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    importance: Mapped[str] = mapped_column(String(16), nullable=False)
    is_in_inbox: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )
    # Sent from this account; cached only inside tracked threads (ADR 0015).
    is_sent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    # When the owner unchecked this message in a review that had picked it (ADR 0017).
    review_declined_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # When the owner wanted this message in a brief the automatic selection didn't give it:
    # picked in a review, or marked "Should have been in my brief" (ADR 0020).
    review_wanted_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Gmail's category tab, star and mailing-list headers (ADR 0020); NULL category is unknown.
    category: Mapped[str | None] = mapped_column(String(16))
    is_starred: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    is_bulk: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    has_attachments: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    body_preview: Mapped[str] = mapped_column(Text, nullable=False, default="")
    web_link: Mapped[str] = mapped_column(Text, nullable=False)
    rank_score: Mapped[int | None] = mapped_column(Integer)
    rank_reasons_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    synced_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    follow_up_reviewed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    follow_up_ambiguous: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    proposal_generation: Mapped[str | None] = mapped_column(String(36))
    latest_analysis_id: Mapped[int | None] = mapped_column(Integer)
    selection_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class ReplyEvidenceTable(Base):
    """Local references only. Cleanup of either cached message forgets the review."""

    __tablename__ = "reply_evidence"

    action_id: Mapped[int] = mapped_column(
        ForeignKey("actions.id", ondelete="CASCADE"), primary_key=True
    )
    question_id: Mapped[int] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"), index=True
    )
    reply_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"), index=True)
    question_version: Mapped[str] = mapped_column(String(64))
    reply_version: Mapped[str] = mapped_column(String(64))
    basis: Mapped[str] = mapped_column(String(64))


class AnalysisTable(DeadlineColumns, Base):
    """Cached structured AI result for one versioned message input."""

    __tablename__ = "analyses"
    __table_args__ = (
        UniqueConstraint(
            "message_id",
            "input_hash",
            "provider",
            "model",
            "prompt_version",
            "schema_version",
            name="uq_analyses_cache_identity",
        ),
        CheckConstraint(
            "confidence >= 0 AND confidence <= 1",
            name="confidence_range",
        ),
        CheckConstraint(_PRECISION_CHECK, name="deadline_precision_known"),
        CheckConstraint(_FOLLOW_UP_CHECK, name="follow_up_kind_known"),
        Index("ix_analyses_message_id", "message_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[int] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"),
        nullable=False,
    )
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    action_required: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    action_text: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    evidence: Mapped[str] = mapped_column(Text, nullable=False)
    analyzed_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    # The follow-up signal (ADR 0016); rows from before schema 7 read "none".
    follow_up_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default="none", server_default="none"
    )
    follow_up_evidence: Mapped[str | None] = mapped_column(String(160))
    events_json: Mapped[dict[str, object] | None] = mapped_column(JSON(none_as_null=True))
    verification: Mapped[str | None] = mapped_column(String(64))
    output_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class DigestTable(Base):
    """One daily brief for one account and local date."""

    __tablename__ = "digests"
    __table_args__ = (
        UniqueConstraint("account_id", "local_date", name="uq_digests_account_local_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"),
        nullable=False,
    )
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    timezone_name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    generated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    # Brief coverage; every column is NULL for briefs saved before M4.
    sync_complete: Mapped[bool | None] = mapped_column(Boolean)
    shortlisted_count: Mapped[int | None] = mapped_column(Integer)
    analyzed_count: Mapped[int | None] = mapped_column(Integer)
    reused_count: Mapped[int | None] = mapped_column(Integer)
    failed_count: Mapped[int | None] = mapped_column(Integer)
    skipped_count: Mapped[int | None] = mapped_column(Integer)
    # Messages an automatic run left for the next review (ADR 0017); 0 for older briefs.
    deferred_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    ai_provider: Mapped[str | None] = mapped_column(String(64))
    ai_model: Mapped[str | None] = mapped_column(String(128))
    generation: Mapped[str | None] = mapped_column(String(36))
    derivation_state: Mapped[str | None] = mapped_column(String(16))
    derivation_json: Mapped[dict[str, object] | None] = mapped_column(JSON(none_as_null=True))


class AIConsentTable(Base):
    """Per-account consent to send minimized email content to one AI provider."""

    __tablename__ = "ai_consents"
    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "provider",
            "disclosure_version",
            name="uq_ai_consents_scope",
        ),
        CheckConstraint(
            f"auto_send_limit BETWEEN 0 AND {AUTO_SEND_LIMIT_MAX}", name="auto_send_limit_range"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    disclosure_version: Mapped[str] = mapped_column(String(32), nullable=False)
    granted_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    revoked_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Unlike timestamps, a grant epoch cannot repeat when consent is revoked and
    # reissued at the same instant. ORM updates also compare the original epoch.
    grant_epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    __mapper_args__ = {"version_id_col": grant_epoch}
    # How many messages an automatic run may send without asking, and since when (ADR 0017).
    # It belongs to this consent: revoking the consent, or a new disclosure version, ends it.
    auto_send_limit: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    auto_send_granted_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())


class DigestItemTable(Base):
    """Ordered membership of a message and analysis in a digest."""

    __tablename__ = "digest_items"
    __table_args__ = (
        UniqueConstraint("digest_id", "position", name="uq_digest_items_digest_position"),
        CheckConstraint("position >= 0", name="position_nonnegative"),
    )

    digest_id: Mapped[int] = mapped_column(
        ForeignKey("digests.id", ondelete="CASCADE"),
        primary_key=True,
    )
    message_id: Mapped[int] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"),
        primary_key=True,
    )
    analysis_id: Mapped[int | None] = mapped_column(ForeignKey("analyses.id", ondelete="SET NULL"))
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    section: Mapped[str] = mapped_column(String(32), nullable=False)


class SyncRunTable(Base):
    """Auditable state of one mailbox synchronization attempt."""

    __tablename__ = "sync_runs"
    __table_args__ = (
        CheckConstraint("range_end_utc > range_start_utc", name="valid_range"),
        CheckConstraint("page_count >= 0", name="page_count_nonnegative"),
        CheckConstraint("message_count >= 0", name="message_count_nonnegative"),
        Index("ix_sync_runs_account_started", "account_id", "started_at_utc"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"),
        nullable=False,
    )
    range_start_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    range_end_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    started_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    completed_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    page_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    message_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    sanitized_error_code: Mapped[str | None] = mapped_column(String(128))
    inbox_continuation: Mapped[str | None] = mapped_column(Text)
    failed_message_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )


class InboxScanMessageTable(Base):
    """Transient observations of one resumable Inbox scan."""

    __tablename__ = "inbox_scan_messages"
    sync_run_id: Mapped[int] = mapped_column(
        ForeignKey("sync_runs.id", ondelete="CASCADE"), primary_key=True
    )
    message_id: Mapped[int] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True
    )


class LifeAreaTable(Base):
    __tablename__ = "life_areas"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_life_areas_public_id"),
        CheckConstraint("revision >= 1", name="revision_positive"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    deleted_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())

    __mapper_args__ = {"version_id_col": revision, "version_id_generator": False}


class ProjectTable(Base):
    __tablename__ = "projects"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_projects_public_id"),
        CheckConstraint("revision >= 1", name="revision_positive"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False)
    area_public_id: Mapped[str | None] = mapped_column(
        ForeignKey("life_areas.public_id", ondelete="SET NULL")
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    archived_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())

    __mapper_args__ = {"version_id_col": revision, "version_id_generator": False}


class DayPlanTable(Base):
    __tablename__ = "day_plans"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_day_plans_public_id"),
        UniqueConstraint("local_date", name="uq_day_plans_local_date"),
        CheckConstraint("revision >= 1", name="revision_positive"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    creation_zone: Mapped[str] = mapped_column(String(128), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    __mapper_args__ = {"version_id_col": revision, "version_id_generator": False}


class DayPlanItemTable(Base):
    __tablename__ = "day_plan_items"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_day_plan_items_public_id"),
        UniqueConstraint("plan_id", "task_public_id", name="uq_day_plan_items_plan_task"),
        UniqueConstraint("plan_id", "position", name="uq_day_plan_items_plan_position"),
        CheckConstraint("position >= 0", name="position_nonnegative"),
        Index("ix_day_plan_items_task_public_id", "task_public_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    plan_id: Mapped[int] = mapped_column(ForeignKey("day_plans.id", ondelete="CASCADE"))
    task_public_id: Mapped[str] = mapped_column(ForeignKey("actions.public_id", ondelete="CASCADE"))
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class ActionSeriesTable(Base):
    """A repeating task's series (B05): its rule, and the template its later occurrences are
    made from. Its occurrences are ordinary actions; the series has no account and is never
    deleted with one of them, so their history stays together."""

    __tablename__ = "action_series"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_action_series_public_id"),
        CheckConstraint(_REPEAT_FREQUENCY_CHECK, name="frequency_known"),
        CheckConstraint(
            "CASE WHEN frequency = 'weekly' THEN weekday_mask BETWEEN 1 AND 127"
            " ELSE weekday_mask = 0 END",
            name="weekdays_weekly",
        ),
        CheckConstraint(
            "(frequency = 'monthly_day') = (month_day IS NOT NULL)"
            " AND (month_day IS NULL OR month_day BETWEEN 1 AND 31)",
            name="month_day_monthly",
        ),
        CheckConstraint(_OWNERSHIP_CHECK, name="ownership_known"),
        CheckConstraint(_PRIORITY_CHECK, name="priority_known"),
        CheckConstraint(
            f"estimate_minutes IS NULL OR estimate_minutes BETWEEN 1 AND {ESTIMATE_MAX_MINUTES}",
            name="estimate_minutes_range",
        ),
        CheckConstraint("revision >= 1", name="revision_positive"),
        CheckConstraint(_PERSON_LENGTH_CHECK, name="person_length"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    frequency: Mapped[str] = mapped_column(String(16), nullable=False)
    weekday_mask: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    month_day: Mapped[int | None] = mapped_column(Integer)
    end_date: Mapped[date | None] = mapped_column(Date)
    # The template: what a later occurrence starts with. Its date comes from the rule.
    project_public_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.public_id", ondelete="SET NULL")
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    ownership: Mapped[str] = mapped_column(String(16), nullable=False)
    person: Mapped[str | None] = mapped_column(Text)  # Who later repeats wait on or are for.
    priority: Mapped[str | None] = mapped_column(String(16))
    effort: Mapped[str | None] = mapped_column(String(16))
    estimate_minutes: Mapped[int | None] = mapped_column(Integer)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    steps_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    tags_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    ended_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())  # Repeats stopped.
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    __mapper_args__ = {"version_id_col": revision, "version_id_generator": False}


class ActionTable(DeadlineColumns, Base):
    """An action the owner accepted.

    Actions have no account foreign key: they belong to the owner and outlive account or
    message deletion through the snapshots in their sources.
    """

    __tablename__ = "actions"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_actions_public_id"),
        CheckConstraint("status IN ('open','completed','skipped')", name="status_known"),
        CheckConstraint(_OWNERSHIP_CHECK, name="ownership_known"),
        CheckConstraint(_PRECISION_CHECK, name="deadline_precision_known"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        CheckConstraint(
            "capture_origin IN ('legacy','direct','quick_capture')", name="capture_origin_known"
        ),
        CheckConstraint(
            f"estimate_minutes IS NULL OR estimate_minutes BETWEEN 1 AND {ESTIMATE_MAX_MINUTES}",
            name="estimate_minutes_range",
        ),
        CheckConstraint(_PRIORITY_CHECK, name="priority_known"),
        CheckConstraint(_DEADLINE_ORIGIN_CHECK, name="deadline_origin_known"),
        CheckConstraint(
            "(deadline_origin IS NULL) = (deadline_precision = 'none')", name="deadline_origin_set"
        ),
        CheckConstraint(
            "stated_deadline_precision IN ('none','unresolved','date','datetime')",
            name="stated_deadline_precision_known",
        ),
        CheckConstraint(_PERSON_LENGTH_CHECK, name="person_length"),
        CheckConstraint("(person IS NULL) = (person_key IS NULL)", name="person_key_set"),
        CheckConstraint(
            "(ownership = 'waiting_for') = (waiting_since_utc IS NOT NULL)",
            name="waiting_since_set",
        ),
        # One occurrence per series and date, so making the next one twice makes one.
        UniqueConstraint("series_id", "occurrence_date", name="uq_actions_series_occurrence"),
        Index("ix_actions_status", "status"),
        Index("ix_actions_follows_action_id", "follows_action_id"),
        Index("ix_actions_person_key", "person_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    capture_origin: Mapped[str] = mapped_column(
        String(16), nullable=False, default="legacy", server_default="legacy"
    )
    capture_processed_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    project_public_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.public_id", ondelete="SET NULL")
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    ownership: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    effort: Mapped[str | None] = mapped_column(String(16))
    estimate_minutes: Mapped[int | None] = mapped_column(Integer)  # The owner's, never the AI's.
    priority: Mapped[str | None] = mapped_column(String(16))  # The owner's, never the AI's.
    suggested_target_date: Mapped[date | None] = mapped_column(Date)
    target_reason: Mapped[str | None] = mapped_column(String(32))
    target_date: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    evidence: Mapped[str | None] = mapped_column(Text)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    completed_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    deleted_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    # The owner's "seen" watermark for later messages in the action's threads (ADR 0015).
    thread_seen_until_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # A repeating task's series and this occurrence's own date in it (B05), and the
    # occurrence whose completion or skip made this one.
    series_id: Mapped[int | None] = mapped_column(
        ForeignKey("action_series.id", ondelete="SET NULL")
    )
    occurrence_date: Mapped[date | None] = mapped_column(Date)
    follows_action_id: Mapped[int | None] = mapped_column(
        ForeignKey("actions.id", ondelete="SET NULL")
    )
    # Who set the deadline (B06): 'email' or 'owner', NULL exactly when there is none.
    deadline_origin: Mapped[str | None] = mapped_column(String(8))
    # The email's deadline the owner last replaced or cleared (B06), stored as the deadline
    # columns store one; 'none' when there is none.
    stated_deadline_text: Mapped[str | None] = mapped_column(Text)
    stated_deadline_precision: Mapped[str] = mapped_column(
        String(16), nullable=False, default="none", server_default="none"
    )
    stated_deadline_date: Mapped[date | None] = mapped_column(Date)
    stated_deadline_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    stated_deadline_timezone: Mapped[str | None] = mapped_column(String(128))
    # Who the task waits on, or is for (B08): the owner's text, with the key it is matched
    # by (person_key), and when it last became someone else's to do, set exactly while it
    # waits for someone.
    person: Mapped[str | None] = mapped_column(Text)
    person_key: Mapped[str | None] = mapped_column(Text)
    waiting_since_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())

    __mapper_args__ = {"version_id_col": revision, "version_id_generator": False}


class ActionTagTable(Base):
    """One of the owner's tags on an action. A tag is its name: tasks share a tag when
    their ``name_key`` (``tag_key``) matches, so there is no tag record to keep in step."""

    __tablename__ = "action_tags"
    __table_args__ = (
        UniqueConstraint("action_id", "name_key", name="uq_action_tags_name"),
        CheckConstraint(f"length(name) BETWEEN 1 AND {TAG_MAX_CHARS}", name="name_length"),
        Index("ix_action_tags_name_key", "name_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    action_id: Mapped[int] = mapped_column(
        ForeignKey("actions.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    name_key: Mapped[str] = mapped_column(Text, nullable=False)


class TaskCommandTable(Base):
    """Durable create receipts; no FK so purging a task cannot make a retry recreate it."""

    __tablename__ = "task_commands"
    __table_args__ = (
        CheckConstraint("length(command_id) = 36", name="command_id_length"),
        CheckConstraint("operation = 'task.create'", name="operation_known"),
        CheckConstraint(
            "length(input_hash) = 64 AND input_hash NOT GLOB '*[^0-9a-f]*'",
            name="input_hash_valid",
        ),
        CheckConstraint("result_revision >= 1", name="result_revision_positive"),
    )

    command_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    result_public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    result_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class NoteCommandTable(Base):
    """Durable create receipts; no FK so purging a note cannot make a retry recreate it."""

    __tablename__ = "note_commands"
    __table_args__ = (
        CheckConstraint("length(command_id) = 36", name="command_id_length"),
        CheckConstraint("operation = 'note.create'", name="operation_known"),
        CheckConstraint(
            "length(input_hash) = 64 AND input_hash NOT GLOB '*[^0-9a-f]*'",
            name="input_hash_valid",
        ),
        CheckConstraint("result_revision >= 1", name="result_revision_positive"),
    )

    command_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    result_public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    result_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class ActionActivityTable(Base):
    """Append-only owner activity; saved in the transaction that changes the action."""

    __tablename__ = "action_activity"
    __table_args__ = (
        UniqueConstraint("action_id", "revision", name="uq_action_activity_revision"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        Index("ix_action_activity_action_id", "action_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    action_id: Mapped[int] = mapped_column(ForeignKey("actions.id", ondelete="CASCADE"))
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    occurred_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    previous_status: Mapped[str | None] = mapped_column(String(16))
    previous_completed_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    undo_of_revision: Mapped[int | None] = mapped_column(Integer)
    previous_source_count: Mapped[int | None] = mapped_column(Integer)
    project_public_id: Mapped[str | None] = mapped_column(String(36))
    area_public_id: Mapped[str | None] = mapped_column(String(36))
    legacy: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class ActionSuggestionTable(DeadlineColumns, Base):
    """One validated action suggested by a cached analysis, at its position."""

    __tablename__ = "action_suggestions"
    __table_args__ = (
        UniqueConstraint("analysis_id", "position", name="uq_action_suggestions_position"),
        UniqueConstraint("analysis_id", "fingerprint", name="uq_action_suggestions_fingerprint"),
        CheckConstraint("position >= 0", name="position_nonnegative"),
        CheckConstraint(_OWNERSHIP_CHECK, name="ownership_known"),
        CheckConstraint(_PRECISION_CHECK, name="deadline_precision_known"),
        # A deleted suggestion's ID is never given to another, so a stale ID fails.
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    analysis_id: Mapped[int] = mapped_column(
        ForeignKey("analyses.id", ondelete="CASCADE"),
        nullable=False,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    ownership: Mapped[str] = mapped_column(String(16), nullable=False)
    effort: Mapped[str | None] = mapped_column(String(16))
    suggested_target_date: Mapped[date | None] = mapped_column(Date)
    target_reason: Mapped[str | None] = mapped_column(String(32))
    steps_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    evidence: Mapped[str | None] = mapped_column(Text)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)


class ActionStepTable(Base):
    """One ordered step of an accepted action's plan."""

    __tablename__ = "action_steps"
    __table_args__ = (
        CheckConstraint("position >= 0", name="position_nonnegative"),
        Index("ix_action_steps_action_id", "action_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    action_id: Mapped[int] = mapped_column(
        ForeignKey("actions.id", ondelete="CASCADE"),
        nullable=False,
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    done: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    done_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())


class ActionSourceTable(Base):
    """A snapshot of a message an action came from; it stays when the message goes."""

    __tablename__ = "action_sources"
    __table_args__ = (
        UniqueConstraint("action_id", "provider_message_id", name="uq_action_sources_message"),
        Index("ix_action_sources_message_id", "message_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    action_id: Mapped[int] = mapped_column(
        ForeignKey("actions.id", ondelete="CASCADE"),
        nullable=False,
    )
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id", ondelete="SET NULL"))
    provider_message_id: Mapped[str] = mapped_column(String(512), nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sender_address: Mapped[str] = mapped_column(String(320), nullable=False)
    web_link: Mapped[str] = mapped_column(Text, nullable=False)
    received_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    # The message's provider, account and thread, so its thread can be tracked (ADR 0015).
    # NULL for sources whose email had left local mail before revision 0010.
    provider: Mapped[str | None] = mapped_column(String(32))
    provider_account_id: Mapped[str | None] = mapped_column(String(255))
    provider_thread_id: Mapped[str | None] = mapped_column(String(512))
    # A reply confirming the current deadline needs no proposal but still overrides
    # earlier instructions for this action in this thread, even after mail eviction.
    deadline_confirmed_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())


class SuggestionDecisionTable(Base):
    """The owner's decision on one suggestion, kept per provider message and title fingerprint.

    Decisions have no message or account foreign key: they are keyed by the provider
    account and message IDs, so they survive message, cache and account deletion.
    """

    __tablename__ = "suggestion_decisions"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "provider_account_id",
            "provider_message_id",
            "fingerprint",
            name="uq_suggestion_decisions_identity",
        ),
        CheckConstraint("decision IN ('accepted','dismissed')", name="decision_known"),
        Index("ix_suggestion_decisions_action_id", "action_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_account_id: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_message_id: Mapped[str] = mapped_column(String(512), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    action_id: Mapped[int | None] = mapped_column(ForeignKey("actions.id", ondelete="SET NULL"))
    decided_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class ActionProposalTable(DeadlineColumns, Base):
    """A later email's proposed update to an action, applied only by the owner (ADR 0016).

    It keeps a snapshot of the email, so it outlives the cached message. ``previous_json``,
    ``source_added`` and ``applied_revision`` record what applying changed, for Undo.
    """

    __tablename__ = "action_proposals"
    __table_args__ = (
        UniqueConstraint(
            "action_id", "provider_message_id", "kind", name="uq_action_proposals_identity"
        ),
        CheckConstraint(_PROPOSAL_KIND_CHECK, name="kind_known"),
        CheckConstraint(_PROPOSAL_STATE_CHECK, name="state_known"),
        CheckConstraint(_PRECISION_CHECK, name="deadline_precision_known"),
        Index("ix_action_proposals_action_id", "action_id"),
        # A deleted proposal's ID is never given to another, so a stale ID fails.
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    action_id: Mapped[int] = mapped_column(
        ForeignKey("actions.id", ondelete="CASCADE"),
        nullable=False,
    )
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )
    suggested_target_date: Mapped[date | None] = mapped_column(Date)
    target_reason: Mapped[str | None] = mapped_column(String(32))
    evidence: Mapped[str] = mapped_column(String(160), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_account_id: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_message_id: Mapped[str] = mapped_column(String(512), nullable=False)
    provider_thread_id: Mapped[str | None] = mapped_column(String(512))
    subject: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sender_address: Mapped[str] = mapped_column(String(320), nullable=False)
    web_link: Mapped[str] = mapped_column(Text, nullable=False)
    received_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    previous_json: Mapped[dict[str, str | None] | None] = mapped_column(JSON)
    object_text: Mapped[str | None] = mapped_column(String(160))
    repeat_keys: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    basis_revision: Mapped[int | None] = mapped_column(Integer)
    basis_policy: Mapped[str | None] = mapped_column(String(32))
    output_version: Mapped[int | None] = mapped_column(Integer)
    basis_analysis_id: Mapped[int | None] = mapped_column(Integer)
    superseded_by: Mapped[str | None] = mapped_column(String(512))
    blocked_by: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    match_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    source_removed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    row_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    __mapper_args__ = {"version_id_col": row_version}
    source_added: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    applied_revision: Mapped[int | None] = mapped_column(Integer)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    decided_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())


class DraftTable(Base):
    """A draft or note the owner is writing (ADR 0012).

    Drafts have no account foreign key: they belong to the owner. Their action link is
    SET NULL, and the action's title is kept as a snapshot, so they outlive the action. A
    note may also belong to one project (ADR 0027); projects are archived, never purged.
    """

    __tablename__ = "drafts"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_drafts_public_id"),
        CheckConstraint(_DRAFT_KIND_CHECK, name="kind_known"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        CheckConstraint(
            "capture_origin IN ('legacy','direct','quick_capture')", name="capture_origin_known"
        ),
        Index("ix_drafts_updated_at_utc", "updated_at_utc"),
        Index("ix_drafts_action_id", "action_id"),
        Index("ix_drafts_project_public_id", "project_public_id"),
        CheckConstraint(
            "kind = 'note' OR project_public_id IS NULL", name="project_only_for_notes"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    capture_origin: Mapped[str] = mapped_column(
        String(16), nullable=False, default="legacy", server_default="legacy"
    )
    capture_processed_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    to_text: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    cc_text: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    action_id: Mapped[int | None] = mapped_column(ForeignKey("actions.id", ondelete="SET NULL"))
    action_title: Mapped[str | None] = mapped_column(Text)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    deleted_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    # The note's project (ADR 0027): only notes take one, and only the owner sets it.
    project_public_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.public_id", ondelete="SET NULL")
    )

    __mapper_args__ = {"version_id_col": revision, "version_id_generator": False}


class DraftVersionTable(Base):
    """One saved version of a draft's text; numbers only grow, so pruning leaves gaps."""

    __tablename__ = "draft_versions"
    __table_args__ = (
        UniqueConstraint("draft_id", "number", name="uq_draft_versions_number"),
        CheckConstraint("number >= 1", name="number_positive"),
        CheckConstraint(_DRAFT_ORIGIN_CHECK, name="origin_known"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    draft_id: Mapped[int] = mapped_column(
        ForeignKey("drafts.id", ondelete="CASCADE"),
        nullable=False,
    )
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    to_text: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    cc_text: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class DraftSourceTable(Base):
    """A snapshot of an email a draft came from; it stays when the message goes."""

    __tablename__ = "draft_sources"
    __table_args__ = (
        UniqueConstraint("draft_id", "provider_message_id", name="uq_draft_sources_message"),
        Index("ix_draft_sources_message_id", "message_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    draft_id: Mapped[int] = mapped_column(
        ForeignKey("drafts.id", ondelete="CASCADE"),
        nullable=False,
    )
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id", ondelete="SET NULL"))
    provider_message_id: Mapped[str] = mapped_column(String(512), nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sender_address: Mapped[str] = mapped_column(String(320), nullable=False)
    web_link: Mapped[str] = mapped_column(Text, nullable=False)
    received_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class OwnerConsentTable(Base):
    """The owner's consent to one use of an AI provider, such as drafting (ADR 0013).

    It mirrors ``ai_consents`` without an account: drafting consent belongs to the owner.
    A consent is active until it is revoked.
    """

    __tablename__ = "owner_consents"
    __table_args__ = (
        UniqueConstraint("provider", "scope", "disclosure_version", name="uq_owner_consents_scope"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    scope: Mapped[str] = mapped_column(String(32), nullable=False)
    disclosure_version: Mapped[str] = mapped_column(String(16), nullable=False)
    granted_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    revoked_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())


class DraftGenerationTable(Base):
    """How a generated draft version was made; it goes when its version is pruned."""

    __tablename__ = "draft_generations"
    __table_args__ = (
        UniqueConstraint("version_id", name="uq_draft_generations_version"),
        CheckConstraint(_DRAFT_TONE_CHECK, name="tone_known"),
        CheckConstraint(_DRAFT_LENGTH_CHECK, name="length_known"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    version_id: Mapped[int] = mapped_column(
        ForeignKey("draft_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    tone: Mapped[str] = mapped_column(String(16), nullable=False)
    length: Mapped[str] = mapped_column(String(16), nullable=False)
    parts_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    instructions: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    missing_context_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


def _range_check(column: str, low: int, high: int) -> CheckConstraint:
    return CheckConstraint(
        f"{column} IS NULL OR {column} BETWEEN {low} AND {high}", name=f"{column}_range"
    )


class OwnerPreferencesTable(Base):
    """The owner's preferences: one revisioned row, shared by the desktop and CLI (ADR 0014).

    No row means the defaults. A NULL AI limit means "use the default".
    """

    __tablename__ = "owner_preferences"
    __table_args__ = (
        CheckConstraint("id = 1", name="single_row"),
        CheckConstraint(
            f"shortlist_limit BETWEEN 1 AND {SHORTLIST_LIMIT_MAX}", name="shortlist_limit_range"
        ),
        CheckConstraint("analysis_mode IN ('cloud', 'local')", name="analysis_mode_known"),
        CheckConstraint(
            f"local_message_limit BETWEEN 1 AND {LOCAL_MESSAGE_LIMIT_MAX}",
            name="local_message_limit_range",
        ),
        CheckConstraint(_DEFAULT_TONE_CHECK, name="draft_tone_known"),
        CheckConstraint(_DEFAULT_LENGTH_CHECK, name="draft_length_known"),
        CheckConstraint(_REFRESH_INTERVAL_CHECK, name="refresh_interval_known"),
        _range_check("ai_batch_size", 1, MAX_ANALYSIS_BATCH),
        _range_check("ai_body_character_limit", 1, AI_BODY_CHARS_MAX),
        _range_check("ai_max_output_tokens", AI_OUTPUT_TOKENS_MIN, AI_OUTPUT_TOKENS_MAX),
        _range_check("ai_max_requests_per_run", 1, AI_REQUESTS_MAX),
        _range_check("ai_timeout_seconds", AI_TIMEOUT_MIN, AI_TIMEOUT_MAX),
        CheckConstraint("revision >= 1", name="revision_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    time_zone: Mapped[str | None] = mapped_column(String(64))
    shortlist_limit: Mapped[int] = mapped_column(
        Integer, nullable=False, default=SHORTLIST_LIMIT_MAX, server_default=text("10")
    )
    analysis_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="cloud", server_default="cloud"
    )
    local_message_limit: Mapped[int] = mapped_column(
        Integer, nullable=False, default=LOCAL_MESSAGE_LIMIT_MAX, server_default=text("20")
    )
    excluded_senders_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    # Mail from these ranks higher (ADR 0020).
    important_senders_json: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default=text("'[]'")
    )
    draft_tone: Mapped[str] = mapped_column(
        String(16), nullable=False, default="neutral", server_default="neutral"
    )
    draft_length: Mapped[str] = mapped_column(
        String(16), nullable=False, default="medium", server_default="medium"
    )
    ai_batch_size: Mapped[int | None] = mapped_column(Integer)
    ai_body_character_limit: Mapped[int | None] = mapped_column(Integer)
    ai_max_output_tokens: Mapped[int | None] = mapped_column(Integer)
    ai_max_requests_per_run: Mapped[int | None] = mapped_column(Integer)
    ai_timeout_seconds: Mapped[float | None] = mapped_column(Float)
    # Automatic refresh while the desktop is open (ADR 0017): on launch, and every N minutes.
    refresh_on_launch: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    refresh_interval_minutes: Mapped[int | None] = mapped_column(Integer)
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


_EVENT_TIMING_CHECK = (
    "(all_day = 1 AND start_date IS NOT NULL AND last_date IS NOT NULL"
    " AND last_date >= start_date AND starts_at_utc IS NULL AND ends_at_utc IS NULL)"
    " OR (all_day = 0 AND starts_at_utc IS NOT NULL AND ends_at_utc IS NOT NULL"
    " AND ends_at_utc > starts_at_utc AND start_date IS NULL AND last_date IS NULL)"
)


_GOOGLE_TIMING_CHECK = (
    "(all_day = 1 AND start_date IS NOT NULL AND last_date IS NOT NULL"
    " AND last_date >= start_date AND starts_at_utc IS NULL AND ends_at_utc IS NULL)"
    " OR (all_day = 0 AND starts_at_utc IS NOT NULL AND ends_at_utc IS NOT NULL"
    " AND ends_at_utc >= starts_at_utc AND start_date IS NULL AND last_date IS NULL)"
)


class CalendarEventTable(Base):
    """One of the owner's calendar events (ADR 0018).

    Events have no account foreign key: they belong to the owner. A timed event keeps two
    UTC instants and the zone it was entered in; an all-day event keeps its first and last
    local days. The CHECK keeps the two shapes apart. ``busy`` says whether the event takes
    its time (ADR 0029). Rows change only through ORM objects.
    """

    __tablename__ = "calendar_events"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_calendar_events_public_id"),
        CheckConstraint(_EVENT_TIMING_CHECK, name="timing_shape"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        Index("ix_calendar_events_starts_at_utc", "starts_at_utc"),
        Index("ix_calendar_events_start_date", "start_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    all_day: Mapped[bool] = mapped_column(Boolean, nullable=False)
    starts_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    ends_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    start_date: Mapped[date | None] = mapped_column(Date)
    last_date: Mapped[date | None] = mapped_column(Date)
    time_zone: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    deleted_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    busy: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=true())


class WorkBlockTable(Base):
    """Time the owner set aside for one task (ADR 0028).

    A block belongs to its task, and goes with it when the task is purged, but never changes
    it: a block has its own revision. Unscheduling is soft, so Undo can bring it back. Rows
    change only through ORM objects.
    """

    locked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )

    __tablename__ = "work_blocks"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_work_blocks_public_id"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        CheckConstraint("ends_at_utc > starts_at_utc", name="ends_after_start"),
        Index("ix_work_blocks_starts_at_utc", "starts_at_utc"),
        Index("ix_work_blocks_action_id", "action_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    action_id: Mapped[int] = mapped_column(
        ForeignKey("actions.id", ondelete="CASCADE"), nullable=False
    )
    starts_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    ends_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    time_zone: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    deleted_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class GoogleCalendarTable(Base):
    """A calendar shown in the owner's Google Calendar, cached to show its events (ADR 0018).

    Provider data, not the owner's: replaced by every sync and removed on disconnect; one the
    owner unticks in Google goes with its events. The synced days and time are when a sync
    last dealt with it, in the owner's zone then: its events were read, or the read failed
    and it kept what it had.
    """

    successful_from: Mapped[date | None] = mapped_column(Date)
    successful_until: Mapped[date | None] = mapped_column(Date)
    successful_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    successful_zone: Mapped[str | None] = mapped_column(String(64))
    read_failed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )

    __tablename__ = "google_calendars"
    __table_args__ = (UniqueConstraint("calendar_id", name="uq_google_calendars_calendar_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    calendar_id: Mapped[str] = mapped_column(String(1024), nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False)
    synced_from: Mapped[date | None] = mapped_column(Date)
    synced_until: Mapped[date | None] = mapped_column(Date)
    synced_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class GoogleEventTable(Base):
    """One cached Google event (ADR 0018): what the Calendar page shows, nothing more.

    Descriptions, locations, guests and conference details are never requested, so never
    stored. ``busy`` is Google's "Show as" (ADR 0029).
    """

    __tablename__ = "google_events"
    __table_args__ = (
        UniqueConstraint("calendar_row_id", "event_id", name="uq_google_events_calendar_row_id"),
        CheckConstraint(_GOOGLE_TIMING_CHECK, name="timing_shape"),
        Index("ix_google_events_starts_at_utc", "starts_at_utc"),
        Index("ix_google_events_start_date", "start_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    calendar_row_id: Mapped[int] = mapped_column(
        ForeignKey("google_calendars.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[str] = mapped_column(String(1024), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    all_day: Mapped[bool] = mapped_column(Boolean, nullable=False)
    starts_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    ends_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    start_date: Mapped[date | None] = mapped_column(Date)
    last_date: Mapped[date | None] = mapped_column(Date)
    web_link: Mapped[str | None] = mapped_column(Text)
    fetched_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    busy: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=true())


_BUFFER_CHECK = f"buffer_minutes IN ({', '.join(str(minutes) for minutes in BUFFER_CHOICES)})"


class WorkingHoursTable(Base):
    """The owner's weekly working hours and buffer (ADR 0029): one revisioned row.

    No row means none were set. ``windows_json`` holds seven lists, Monday first, of
    ``[start_minute, end_minute]`` pairs. It is the owner's, apart from the preferences row,
    so a calendar setting can never stop email work, and changes only through ORM objects.
    """

    buffer_before_minutes: Mapped[int | None] = mapped_column(Integer)
    buffer_after_minutes: Mapped[int | None] = mapped_column(Integer)
    overrides_json: Mapped[list[dict[str, object]]] = mapped_column(
        JSON, nullable=False, default=list, server_default=text("'[]'")
    )

    __tablename__ = "working_hours"
    __table_args__ = (
        CheckConstraint("id = 1", name="single_row"),
        CheckConstraint(_BUFFER_CHECK, name="buffer_minutes_known"),
        CheckConstraint("revision >= 1", name="revision_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    windows_json: Mapped[list[list[list[int]]]] = mapped_column(JSON, nullable=False)
    buffer_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class GoogleCalendarStateTable(Base):
    """Cache control metadata, not an owner record; unknown on upgrade/restore."""

    __tablename__ = "google_calendar_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("list_succeeded IN (0,1)", name="list_succeeded_boolean"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    generation: Mapped[str] = mapped_column(String(36), nullable=False)
    list_succeeded: Mapped[bool] = mapped_column(Boolean, nullable=False)
    listed_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    first_day: Mapped[date | None] = mapped_column(Date)
    last_day: Mapped[date | None] = mapped_column(Date)
    time_zone: Mapped[str | None] = mapped_column(String(64))


class BlockCommandTable(Base):
    """Manual retry receipts; no owner text or foreign keys to purged results."""

    __tablename__ = "block_commands"
    command_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    result_public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    result_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    result_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    previous: Mapped[dict[str, object] | None] = mapped_column(JSON)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class PlanningCommandTable(Base):
    """Add-only scheduling batch receipts contain control IDs/revisions, never owner text."""

    __tablename__ = "planning_commands"
    __table_args__ = (
        CheckConstraint("length(command_id) = 36", name="command_id_length"),
        CheckConstraint("operation IN ('apply','undo')", name="operation_known"),
        CheckConstraint(
            "length(input_hash) = 64 AND input_hash NOT GLOB '*[^0-9a-f]*'", name="input_hash_valid"
        ),
    )
    command_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    results: Mapped[list[dict[str, str | int]]] = mapped_column(JSON, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class MetricDefinitionTable(Base):
    __tablename__ = "metric_definitions"
    __table_args__ = (
        CheckConstraint("length(public_id) = 36", name="public_id_length"),
        CheckConstraint("length(name) BETWEEN 1 AND 120", name="name_length"),
        CheckConstraint("length(unit) BETWEEN 1 AND 32", name="unit_length"),
        CheckConstraint("kind IN ('amount','point_value')", name="kind_known"),
        CheckConstraint("scale BETWEEN 0 AND 6", name="scale_valid"),
        CheckConstraint("version = 1 AND revision >= 1", name="versions_valid"),
        CheckConstraint("allow_negative IN (0,1) AND archived IN (0,1)", name="flags_valid"),
    )
    public_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    unit: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    scale: Mapped[int] = mapped_column(Integer, nullable=False)
    allow_negative: Mapped[bool] = mapped_column(Boolean, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class MetricEntryTable(Base):
    __tablename__ = "metric_entries"
    __table_args__ = (
        CheckConstraint("length(public_id) = 36", name="public_id_length"),
        CheckConstraint("definition_version = 1 AND revision >= 1", name="versions_valid"),
        CheckConstraint(
            "typeof(value_scaled) = 'integer' AND "
            "value_scaled BETWEEN -1000000000000000 AND 1000000000000000",
            name="value_valid",
        ),
        Index("ix_metric_entries_definition_date", "definition_id", "local_date", "public_id"),
    )
    public_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    definition_id: Mapped[str] = mapped_column(
        ForeignKey("metric_definitions.public_id", ondelete="RESTRICT")
    )
    definition_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    value_scaled: Mapped[int] = mapped_column(Integer, nullable=False)
    local_date: Mapped[date] = mapped_column(Date, nullable=False)
    zone: Mapped[str] = mapped_column(String(64), nullable=False)
    project_public_id: Mapped[str | None] = mapped_column(
        ForeignKey("projects.public_id", ondelete="RESTRICT")
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    deleted_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())


class MetricEntryChangeTable(Base):
    __tablename__ = "metric_entry_changes"
    __table_args__ = (
        UniqueConstraint("entry_id", "revision", name="uq_metric_entry_changes_revision"),
        CheckConstraint("revision >= 1", name="revision_valid"),
        CheckConstraint(
            "operation IN ('create','edit','delete','restore','undo')", name="operation_known"
        ),
        CheckConstraint(
            "corrects_revision IS NULL OR "
            "(corrects_revision >= 1 AND corrects_revision < revision)",
            name="correction_valid",
        ),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entry_id: Mapped[str] = mapped_column(
        ForeignKey("metric_entries.public_id", ondelete="CASCADE")
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    state_json: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    corrects_revision: Mapped[int | None] = mapped_column(Integer)
    recorded_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class MetricCommandTable(Base):
    """Text-free receipts survive result purge; portable writing exports omit them."""

    __tablename__ = "metric_commands"
    __table_args__ = (
        CheckConstraint("length(command_id) = 36", name="command_id_length"),
        CheckConstraint(
            "length(result_public_id) = 36 AND result_revision >= 1", name="result_valid"
        ),
        CheckConstraint("result_kind IN ('definition','entry')", name="result_kind_known"),
        CheckConstraint(
            "operation IN ('define','configure','create','edit','delete','restore','undo')",
            name="operation_known",
        ),
        CheckConstraint(
            "length(input_hash) = 64 AND input_hash NOT GLOB '*[^0-9a-f]*'", name="hash_valid"
        ),
    )
    command_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    result_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    result_public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    result_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class DashboardTable(Base):
    __tablename__ = "dashboards"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("revision >= 1", name="revision_valid"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    layout_json: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)


class DashboardCommandTable(Base):
    __tablename__ = "dashboard_commands"
    __table_args__ = (
        CheckConstraint("length(command_id) = 36", name="command_id_length"),
        CheckConstraint("result_revision >= 1", name="revision_valid"),
        CheckConstraint(
            "length(input_hash) = 64 AND input_hash NOT GLOB '*[^0-9a-f]*'", name="hash_valid"
        ),
    )
    command_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    result_revision: Mapped[int] = mapped_column(Integer, nullable=False)


class WeeklyReviewTable(Base):
    """That the owner reviewed a Monday-to-Sunday week (P5-1). It holds no owner text: a
    reflection is an ordinary note, linked by its public ID with no foreign key."""

    __tablename__ = "weekly_reviews"
    __table_args__ = (
        UniqueConstraint("week_start", name="uq_weekly_reviews_week_start"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        CheckConstraint(
            "reflection_note_public_id IS NULL OR length(reflection_note_public_id) = 36",
            name="note_id_length",
        ),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    week_start: Mapped[date] = mapped_column(Date, nullable=False)
    reviewed_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
    reflection_note_public_id: Mapped[str | None] = mapped_column(String(36))
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    __mapper_args__ = {"version_id_col": revision, "version_id_generator": False}


_BREAKDOWN_OUTCOME_CHECK = (
    "outcome IN ('proposed','applied','dismissed','undone','declined','cancelled','failed',"
    "'no_steps')"
)


class TaskBreakdownTable(Base):
    """One AI breakdown generation that reached its preview (ADR 0033): what was asked for
    and how it ended. It holds no owner or AI text. The task is named by its public ID with
    no foreign key, so the record outlives the task, and ``added_step_ids_json`` names the
    step rows an Apply added, which is all an Undo may remove."""

    __tablename__ = "task_breakdowns"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_task_breakdowns_public_id"),
        CheckConstraint("length(public_id) = 36", name="public_id_length"),
        CheckConstraint("length(task_public_id) = 36", name="task_id_length"),
        CheckConstraint(_BREAKDOWN_OUTCOME_CHECK, name="outcome_known"),
        CheckConstraint(
            "proposed_count >= 0 AND applied_count >= 0 AND edited_count >= 0 "
            "AND applied_count <= proposed_count AND edited_count <= applied_count",
            name="counts_valid",
        ),
        CheckConstraint("schema_version >= 1", name="schema_version_positive"),
        CheckConstraint("read_revision >= 1", name="read_revision_positive"),
        CheckConstraint(
            "result_revision IS NULL OR result_revision > read_revision",
            name="result_revision_later",
        ),
        CheckConstraint(
            "(error_code IS NOT NULL) = (outcome = 'failed')", name="error_code_for_failure"
        ),
        Index("ix_task_breakdowns_task_public_id", "task_public_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    task_public_id: Mapped[str] = mapped_column(String(36), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    parts_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    proposed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    applied_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    edited_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64))
    read_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    result_revision: Mapped[int | None] = mapped_column(Integer)
    added_step_ids_json: Mapped[list[int] | None] = mapped_column(JSON)
    created_at_utc: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    decided_at_utc: Mapped[datetime | None] = mapped_column(UTCDateTime())
