# TWO search evaluation

From the repository root, run `uv run python -m scripts.forewit_eval.frozen_retrieval --details`.
The command creates a temporary SQLite database for each preview length. It calls
the desktop's SearchService for exact and related mail and the optional FTS5 worker
for comparison. The JSON lines include ranked IDs, per-slice counts, wins, losses
and paired 95% bootstrap intervals. When FTS5 is unavailable its path retains exact
results. The diagnostic requests 20 rows to measure source recall. The palette
still displays eight.

## How the set was frozen

The 104 synthetic messages cover 100 threads after the protocol cutoff. They
use different senders and text from the 60 development messages. The 100 new
queries follow the six slice sizes in [the protocol](../retrieval.toml).
A second AI agent classified the queries using only messages and query text.
It matched 99 source sets, including all four pairs. We clarified s090 before
scoring because returning a vest deposit could also count as a rowing refund.
The revised query specifically asks about a regatta.

[The manifest](manifest.toml) pins the inputs, protocol and harness by SHA-256
with LF line endings. The hashes were recorded after review and before scoring.
No production ranking changed for this comparison. The published set is now
for regression checks. Use a fresh private set for subsequent model selection.

## Results on SQLite 3.53.1

Top 1 and Hit@5 count the 85 answerable queries with any relevant source in
the respective prefix. Complete@20 requires all sources in an accepted set.
The 15 unanswerable queries are counted separately.

| Preview | Method | Top 1 | Hit@5 | Complete@20 | Sources found / 89 | Unanswerable queries with results / 15 |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 80 | Exact | 34 | 34 | 34 | 34 | 0 |
| 80 | Exact then SQL overlap | 58 | 63 | 66 | 69 | 14 |
| 80 | Exact then BM25 | 58 | 60 | 59 | 62 | 13 |
| 160 | Exact | 41 | 41 | 41 | 41 | 0 |
| 160 | Exact then SQL overlap | 64 | 68 | 71 | 74 | 14 |
| 160 | Exact then BM25 | 64 | 66 | 65 | 68 | 13 |

Both expansions retained every exact result in order for all 200 comparisons
per method. SQL gained 29 and 27 Hit@5 successes at 80 and 160 characters.
The paired differences were 34.1 and 31.8 percentage points, with 95%
intervals of 23.5–44.7 and 22.4–41.2 respectively. The bootstrap resamples
answerable thread clusters 2,000 times with seed 217. Each of those 85
queries has a distinct target thread.

Keep related results opt-in. On s086 the partial match for “FH-4863 wristbands”
is about FH-4862. Fourteen negative queries returned at least one such
unrelated result under SQL. Users need to verify partial matches before
relying on them. SQL found a top-five source for only 8 of 25 paraphrases at
both lengths. These synthetic counts do not predict real mailbox performance.

## Reading the labels

Each line in labels.jsonl links to the corresponding query ID. Grade 2 is a
sufficient source, grade 1 contributes one part of a required pair and grade 0
marks a specific distractor. Unlisted messages have zero relevance. An empty
accepted set means no message answers the query. Labels apply to the original
messages, even if shortening a preview hides a clue. The scorer receives the
labels after retrieval. Search sees only the query and scoped mail metadata.
