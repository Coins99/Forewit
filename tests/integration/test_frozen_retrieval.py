"""Lock the two preview projections and every exact and related product result."""

import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from scripts.forewit_eval.frozen_retrieval import load, replay, summarize


@pytest.mark.parametrize(
    ("chars", "exact_hits", "top_one", "top_five", "ranking_digest"),
    [
        (80, 34, 58, 63, "6383338cf2d093ef38fc021141d83b208a057353eb6efe57eb5fdbae1d45d1f5"),
        (160, 41, 64, 68, "840b249d9d386a36c63339137c51b0d2aba09af554224c0670adf12e7c13e51a"),
    ],
)
async def test_frozen_search_results(
    session: AsyncSession,
    database_path: Path,
    chars: int,
    exact_hits: int,
    top_one: int,
    top_five: int,
    ranking_digest: str,
) -> None:
    messages, queries, labels = load()
    ranks = await replay(session, database_path, messages, queries, chars)
    baseline = summarize(ranks, labels, "exact")
    related = summarize(ranks, labels, "overlap")
    assert baseline["top_1"] == baseline["hit_at_5"] == exact_hits
    assert related["queries"] == 85 and related["empty_queries"] == 15
    assert related["top_1"] == top_one and related["hit_at_5"] == top_five
    assert related["losses"] == 0 and related["wins"] == top_five - exact_hits
    # Partial matches can resemble an absent identifier. Only the explicit expansion
    # should show them. These counts document risk rather than a relevance target.
    assert baseline["empty_with_results"] == 0 and related["empty_with_results"] == 14
    assert ranks["s086"]["exact"] == [] and ranks["s086"]["overlap"] == ["r073"]
    # The optional FTS5 worker may be absent. replay still checks its exact prefix.
    product = {key: [row["exact"], row["overlap"]] for key, row in ranks.items()}
    assert (
        hashlib.sha256(json.dumps(product, sort_keys=True).encode()).hexdigest() == ranking_digest
    )
