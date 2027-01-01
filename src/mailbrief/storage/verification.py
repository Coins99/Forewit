"""Bulk reads of validated cache candidates, and conditional proof backfills."""

from collections import defaultdict
from collections.abc import Sequence

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mailbrief.domain.analysis import ANALYSIS_SCHEMA_VERSION
from mailbrief.storage.tables import ActionSuggestionTable, AnalysisTable, MessageTable


async def verified_rows(
    session: AsyncSession,
    account_id: int,
    ids: Sequence[str],
    provider: str,
    model: str,
    prompt: str,
) -> list[tuple[str, AnalysisTable, list[ActionSuggestionTable]]]:
    """A shortlist is bounded at 20. Ignore ambiguous matches in the caller."""
    if not ids:
        return []
    result = await session.execute(
        select(MessageTable.provider_message_id, AnalysisTable)
        .join(AnalysisTable, AnalysisTable.message_id == MessageTable.id)
        .where(
            MessageTable.account_id == account_id,
            MessageTable.provider_message_id.in_(ids),
            AnalysisTable.provider == provider,
            AnalysisTable.model == model,
            AnalysisTable.prompt_version == prompt,
            AnalysisTable.schema_version == ANALYSIS_SCHEMA_VERSION,
            AnalysisTable.verification.is_not(None),
        )
        .execution_options(populate_existing=True)
    )
    rows = result.tuples().all()
    if not rows:
        return []
    # A message can have older input hashes. Chunk long histories for SQLite.
    children: dict[int, list[ActionSuggestionTable]] = defaultdict(list)
    for start in range(0, len(rows), 100):
        batch = [row.id for _, row in rows[start : start + 100]]
        for child in await session.scalars(
            select(ActionSuggestionTable)
            .where(ActionSuggestionTable.analysis_id.in_(batch))
            .order_by(ActionSuggestionTable.position)
            .execution_options(populate_existing=True)
        ):
            children[child.analysis_id].append(child)
    return [(identifier, row, children[row.id]) for identifier, row in rows]


async def backfill(session: AsyncSession, row_id: int, version: int, proof: str) -> None:
    await session.execute(
        update(AnalysisTable)
        .where(AnalysisTable.id == row_id, AnalysisTable.output_version == version)
        .values(verification=proof)
    )
