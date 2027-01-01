"""Cache identity for deterministic preparation and validated output, without raw mail."""

import hashlib
import json
import zoneinfo
from functools import lru_cache
from importlib.metadata import version
from pathlib import Path

from mailbrief.domain.analysis import ANALYSIS_SCHEMA_VERSION, MessageAnalysis
from mailbrief.domain.messages import NormalizedMessage

PREPARATION_VERSION = 1


@lru_cache(maxsize=64)
def rules(zone: str) -> str:
    """Identify the actual rules, including system tzdb where it takes precedence."""
    zoneinfo.ZoneInfo(zone)  # Validates keys before a path is used.
    for directory in zoneinfo.TZPATH:
        path = Path(directory) / zone
        if path.is_file():
            return hashlib.sha256(path.read_bytes()).hexdigest()
    return version("tzdata")


def output_signature(analysis: MessageAnalysis, output_version: int) -> str:
    """Recognize a damaged output even when a label change requires a full read."""
    data = (output_version, analysis.model_dump(mode="json", exclude={"message_key"}))
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:32]


def certificate(
    message: NormalizedMessage,
    timezone_name: str,
    limit: int,
    provider: str,
    model: str,
    prompt: str,
    input_digest: str,
    analysis: MessageAnalysis,
    output_version: int,
) -> str:
    """A changed child, ordering, limit, label set or input always breaks the proof."""
    payload = (
        message.provider.value,
        message.provider_account_id,
        message.provider_message_id,
        message.conversation_id,
        message.provider_revision,
        message.label_fingerprint,
        message.sender.model_dump(mode="json"),
        message.subject,
        message.received_at_utc.isoformat(),
        message.is_in_inbox,
        message.is_sent,
        timezone_name,
        rules(timezone_name),
        PREPARATION_VERSION,
        limit,
        provider,
        model,
        prompt,
        ANALYSIS_SCHEMA_VERSION,
        input_digest,
        output_version,
    )
    inputs = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:32]
    return inputs + output_signature(analysis, output_version)
