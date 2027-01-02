"""Map Gmail metadata without traversing or retaining MIME bodies."""

import hashlib
import html
import json
import re
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from email.errors import MessageError
from email.header import decode_header, make_header
from email.utils import getaddresses
from urllib.parse import urlencode

from pydantic import HttpUrl, ValidationError

from mailbrief.domain.messages import (
    AccountIdentity,
    EmailContact,
    InboxCategory,
    MessageImportance,
    NormalizedMessage,
)
from mailbrief.providers.gmail.client import message_id
from mailbrief.providers.gmail.errors import response_error

# Gmail's category labels; a message carries at most one.
_CATEGORY_LABELS = {
    "CATEGORY_PERSONAL": InboxCategory.PERSONAL,
    "CATEGORY_SOCIAL": InboxCategory.SOCIAL,
    "CATEGORY_PROMOTIONS": InboxCategory.PROMOTIONS,
    "CATEGORY_UPDATES": InboxCategory.UPDATES,
    "CATEGORY_FORUMS": InboxCategory.FORUMS,
}
# Headers that say a message came from a mailing list; RFC 2369 and RFC 2919.
_LIST_HEADERS = ("list-id", "list-unsubscribe")
# Precedence values bulk senders use (RFC 3834 asks automatic replies to skip them).
_BULK_PRECEDENCE = frozenset({"bulk", "list", "junk"})


def provider_revision(data: dict[str, object]) -> str | None:
    """An opaque per-message revision. Never treat a mailbox cursor as this value."""
    value = data.get("historyId")
    if (
        isinstance(value, str)
        and 0 < len(value) <= 512
        and value.isprintable()
        and value == value.strip()
    ):
        return value
    return None


def label_fingerprint(labels: object) -> str | None:
    """Compare unordered labels without retaining or disclosing user-defined names."""
    if not isinstance(labels, list) or not all(isinstance(item, str) and item for item in labels):
        return None
    return hashlib.sha256(json.dumps(sorted(set(labels))).encode()).hexdigest()


def category(labels: list[str]) -> InboxCategory | None:
    """Gmail's category for these labels, or None when it gave none."""
    return next((_CATEGORY_LABELS[label] for label in labels if label in _CATEGORY_LABELS), None)


def is_bulk(headers: dict[str, list[str]]) -> bool:
    """Whether the headers mark a mailing-list or bulk message; values are only tested."""
    if any(value.strip() for name in _LIST_HEADERS for value in headers.get(name, [])):
        return True
    return any(
        value.strip().casefold() in _BULK_PRECEDENCE for value in headers.get("precedence", [])
    )


def clean_text(value: str, limit: int) -> str:
    """Decode encoded headers and remove terminal/control characters. A malformed encoded
    word (a bad base64 length, an unusable charset name) stays as written."""
    with suppress(ValueError, UnicodeError, LookupError, MessageError):
        value = str(make_header(decode_header(value)))
    return " ".join("".join(c for c in value if c.isprintable() or c.isspace()).split())[:limit]


def contacts(value: str) -> tuple[EmailContact, ...]:
    result: list[EmailContact] = []
    try:
        pairs = getaddresses([value], strict=False)
    except RecursionError:  # The parser recurses once per nested comment "(".
        return ()
    for name, address in pairs:
        try:
            result.append(
                EmailContact(name=clean_text(name, 255) or None, address=clean_text(address, 320))
            )
        except ValidationError:
            continue
    return tuple(result)


def _single_id(headers: dict[str, list[str]], key: str) -> str | None:
    """Accept one literal message identifier. Never join or decode ambiguous headers."""
    values = headers.get(key, [])
    if len(values) != 1:
        return None
    value = values[0].strip(" \t")
    if len(value) > 998 or not value.isascii():
        return None
    return value if re.fullmatch(r"<[\w.+%=-]+@[\w.-]+>", value) else None


def map_metadata(
    data: dict[str, object], account: AccountIdentity, *, review_reply: bool = False
) -> NormalizedMessage:
    """Fail safely on broken identity/time data, tolerate malformed optional headers."""
    try:
        identifier = message_id(data.get("id"))
        thread = message_id(data.get("threadId"))
        timestamp = data.get("internalDate")
        if not isinstance(timestamp, str) or not timestamp.isascii() or not timestamp.isdigit():
            raise ValueError
        received = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=int(timestamp))
        labels = data.get("labelIds", [])
        fingerprint = label_fingerprint(data.get("labelIds"))
        if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
            raise ValueError
        payload = data.get("payload")
        if not isinstance(payload, dict):
            raise ValueError
        headers: dict[str, list[str]] = {}
        raw_headers = payload.get("headers", [])
        if not isinstance(raw_headers, list):
            raise ValueError
        for header in raw_headers:
            if isinstance(header, dict):
                name, value = header.get("name"), header.get("value")
                if isinstance(name, str) and isinstance(value, str):
                    headers.setdefault(name.casefold(), []).append(value[:32_000])
        sender = contacts(", ".join(headers.get("from", [])))
        subject = clean_text(" ".join(headers.get("subject", [])), 998)
        snippet = data.get("snippet", "")
        if not isinstance(snippet, str):
            raise ValueError
        return NormalizedMessage(
            provider=account.provider,
            provider_account_id=account.provider_account_id,
            provider_message_id=identifier,
            provider_revision=provider_revision(data),
            labels_known=fingerprint is not None,
            label_fingerprint=fingerprint,
            conversation_id=thread,
            # This field is part of the persisted content key. Ordinary sync must
            # retain the pre-review normalization, even for noncanonical headers.
            internet_message_id=(
                _single_id(headers, "message-id")
                if review_reply
                else clean_text(" ".join(headers.get("message-id", [])), 998) or None
            ),
            direct_parent_id=_single_id(headers, "in-reply-to") if review_reply else None,
            subject=subject,
            sender=sender[0] if sender else EmailContact(address="unknown@invalid"),
            to_recipients=contacts(", ".join(headers.get("to", []))),
            received_at_utc=received,
            is_read="UNREAD" not in labels,
            is_in_inbox="INBOX" in labels,
            is_sent="SENT" in labels,
            importance=MessageImportance.HIGH
            if "IMPORTANT" in labels
            else MessageImportance.NORMAL,
            # Metadata format does not reliably expose attachment structure; no ranking bonus.
            has_attachments=False,
            category=category(labels),
            is_starred="STARRED" in labels,
            is_bulk=is_bulk(headers),
            body_preview=clean_text(html.unescape(snippet), 2048),
            web_link=HttpUrl(
                "https://mail.google.com/mail/u/?"
                + urlencode({"authuser": account.email_address})
                + "#all/"
                + thread
            ),
        )
    except (ValueError, TypeError, OverflowError, MessageError, RecursionError):
        # One message's metadata, never the page or the sync it belongs to.
        raise response_error("Gmail message metadata could not be normalized.") from None
