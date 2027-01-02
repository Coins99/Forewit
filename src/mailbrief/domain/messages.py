"""Normalized email and ranking models."""

import unicodedata
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Protocol, Self

from pydantic import Field, HttpUrl, field_validator, model_validator

from mailbrief.domain.common import DomainModel, normalize_utc


class ProviderKind(StrEnum):
    """Email providers understood by the provider-neutral domain."""

    GMAIL = "gmail"
    MICROSOFT = "microsoft"


class MessageImportance(StrEnum):
    """Normalized provider importance levels."""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"


class InboxCategory(StrEnum):
    """The tab a provider sorted a message into (Gmail's categories); None when unknown.

    Gmail's Primary tab is ``personal``.
    """

    PERSONAL = "personal"
    SOCIAL = "social"
    PROMOTIONS = "promotions"
    UPDATES = "updates"
    FORUMS = "forums"


class SenderSignal(StrEnum):
    """What the owner's own choices say about a sender's mail (ADR 0020)."""

    WANTED = "wanted"  # Mail the owner wanted, or acted on, more than mail they left out.
    SKIPPED = "skipped"  # Mail the owner left out of reviews, and never wanted or kept.


class SenderHistory(DomainModel):
    """How many of a sender's messages the owner wanted (or acted on), left out of a
    review, and kept in a brief."""

    wanted: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    kept: int = Field(default=0, ge=0)


class RankReason(StrEnum):
    """Auditable inputs to the local ranking score."""

    HIGH_IMPORTANCE = "high_importance"
    LOW_IMPORTANCE = "low_importance"
    UNREAD = "unread"
    DIRECT_RECIPIENT = "direct_recipient"
    HAS_ATTACHMENTS = "has_attachments"
    ACTION_OR_DEADLINE_LANGUAGE = "action_or_deadline_language"
    APPROVAL_OR_REPLY_LANGUAGE = "approval_or_reply_language"
    VERY_RECENT = "very_recent"
    RECENT = "recent"
    AUTOMATED_SENDER = "automated_sender"
    TRACKED_THREAD_REPLY = "tracked_thread_reply"  # A later message in a thread (ADR 0016).
    # The provider's own signals and the owner's choices (ADR 0020).
    STARRED = "starred"
    PROMOTIONS = "promotions"
    SOCIAL = "social"
    UPDATES = "updates"
    FORUMS = "forums"
    BULK_MAIL = "bulk_mail"
    IMPORTANT_SENDER = "important_sender"
    WANTED_SENDER = "wanted_sender"
    SKIPPED_SENDER = "skipped_sender"


class EmailContact(DomainModel):
    """A display name and email address normalized from a provider."""

    name: str | None = Field(default=None, max_length=255)
    address: str = Field(min_length=3, max_length=320)

    @field_validator("address")
    @classmethod
    def validate_address_shape(cls, value: str) -> str:
        """Reject empty local or domain portions without adding a DNS policy."""
        if value.count("@") != 1:
            raise ValueError("email address must contain one @ character")
        local_part, domain = value.rsplit("@", maxsplit=1)
        if not local_part or not domain:
            raise ValueError("email address must contain local and domain portions")
        return value


class AccountIdentity(DomainModel):
    """Provider-neutral identity of a connected mailbox."""

    provider: ProviderKind
    provider_account_id: str = Field(min_length=1, max_length=255)
    email_address: str = Field(min_length=3, max_length=320)
    display_name: str | None = Field(default=None, max_length=255)
    tenant_id: str | None = Field(default=None, max_length=255)
    account_addresses: tuple[str, ...] = ()

    @field_validator("email_address")
    @classmethod
    def validate_email_address(cls, value: str) -> str:
        """Use the same deliberately small validation boundary as contacts."""
        EmailContact(address=value)
        return value


class NormalizedMessage(DomainModel):
    """Provider message metadata used by storage and local ranking."""

    provider: ProviderKind
    provider_account_id: str = Field(min_length=1, max_length=255)
    provider_message_id: str = Field(min_length=1, max_length=512)
    # Only a fresh provider observation may populate these. Cache rows use the defaults.
    provider_revision: str | None = Field(default=None, min_length=1, max_length=512, repr=False)
    labels_known: bool = False
    label_fingerprint: str | None = Field(default=None, repr=False)
    internet_message_id: str | None = Field(default=None, max_length=998)
    # Only the explicit local review requests this. Never exported or cached.
    direct_parent_id: str | None = Field(default=None, max_length=998, repr=False, exclude=True)
    conversation_id: str | None = Field(default=None, max_length=512)
    subject: str = Field(default="", max_length=998)
    sender: EmailContact
    to_recipients: tuple[EmailContact, ...] = ()
    received_at_utc: datetime
    is_read: bool
    is_in_inbox: bool = True
    is_sent: bool = False  # Sent from this account (Gmail's SENT label).
    importance: MessageImportance = MessageImportance.NORMAL
    has_attachments: bool
    # Gmail's category tab, star and mailing-list headers (ADR 0020); only presence of the
    # List-Id, List-Unsubscribe or a bulk Precedence header is kept, never its value.
    category: InboxCategory | None = None
    is_starred: bool = False
    is_bulk: bool = False
    body_preview: str = Field(default="", max_length=2_048)
    web_link: HttpUrl

    @field_validator("received_at_utc")
    @classmethod
    def normalize_received_at(cls, value: datetime) -> datetime:
        return normalize_utc(value)


class SentMessage(Protocol):
    """What tells the owner's own mail apart: a message, or a cached row's few fields."""

    @property
    def is_sent(self) -> bool: ...

    @property
    def sender(self) -> EmailContact: ...


def display_name(name: str | None, address: str) -> str | None:
    """A sender's display name worth showing beside, or sending without, its address; None
    when it is empty, the address itself, or holds an at sign in any Unicode form (a name
    that looks like an address is how a sender poses as another, and it would carry an
    address where only a name may go)."""
    shown = " ".join((name or "").split())
    if not shown or shown.casefold() == address.casefold():
        return None
    return None if "@" in unicodedata.normalize("NFKC", shown) else shown


def own_addresses(primary: str, aliases: Sequence[str] | None) -> frozenset[str]:
    """The account's own addresses, stripped and casefolded for comparing: its primary
    address plus its aliases, whether or not the alias list repeats the primary. Empty
    entries are dropped. Every owner address set is built here."""
    addresses = (primary, *(aliases or ()))
    return frozenset(address.strip().casefold() for address in addresses if address.strip())


def is_own_message(message: SentMessage, addresses: frozenset[str]) -> bool:
    """Whether the owner sent it: Gmail's SENT label, or a sender that is one of the
    account's addresses (an alias the label may not cover). ``addresses`` are the account's
    own, as own_addresses returns them. The one definition ranking, thread activity,
    outside replies and proposals share."""
    return message.is_sent or message.sender.address.strip().casefold() in addresses


class MessagePage(DomainModel):
    """One normalized provider page and its opaque continuation value."""

    page_number: int = Field(ge=1)
    messages: tuple[NormalizedMessage, ...]
    continuation: str | None = Field(default=None, min_length=1)
    failed_message_count: int = Field(default=0, ge=0)
    discarded_ids: frozenset[str] = frozenset()
    discarded_account_id: str | None = Field(default=None, repr=False)


class RankedMessage(DomainModel):
    """A message paired with its deterministic local score."""

    message: NormalizedMessage
    score: int = Field(ge=-1_000, le=1_000)
    reasons: tuple[RankReason, ...] = ()
    # Transient review annotation. Never changes the score, feedback or selection.
    displaced: bool = Field(default=False, exclude=True)

    @model_validator(mode="after")
    def require_unique_reasons(self) -> Self:
        if len(self.reasons) != len(set(self.reasons)):
            raise ValueError("ranking reasons must be unique")
        return self
