# Offline search and triage evaluation

**Keep the desktop defaults.** In the 160-character synthetic replay, latent
vectors found four more paraphrases. None of the 100 questions triggered
aliases. A separate 14-question diagnostic exercises that path. The shadow
classifier displaced three critical messages under every labeling tested.
Both experiments run outside the desktop.

## Reproduce the comparisons

Use Python 3.13 and uv from the repository root. The lab has its own
[project](../scripts/forewit_eval/lab/pyproject.toml) and lock. Setup installs
Python dependencies. The comparisons use local synthetic fixtures, a temporary
SQLite database, and no network calls.

```shell
uv sync --project scripts/forewit_eval/lab --locked
uv run --project scripts/forewit_eval/lab --locked --offline python -m unittest scripts.forewit_eval.lab.test_lab
uv run --project scripts/forewit_eval/lab --locked --offline python -m scripts.forewit_eval.lab
```

Use `--only triage` or `--only retrieval` after the module name to run one
experiment. The [recorded run](../scripts/forewit_eval/lab/results.json)
includes per-slice denominators, paired wins and losses, CPU, wall time and peak
process memory. Timings vary by run. The two replay lengths use the same
104 messages and 100 questions in 100 synthetic threads. Their
[public labels](../scripts/forewit_eval/frozen/README.md) had already been
used in an earlier comparison. These are regression measurements. A shipping
decision requires fresh, independently reviewed data.

The [protocol](../scripts/forewit_eval/lab/protocol.toml) specifies the model
selection rule and limits. The [freeze](../scripts/forewit_eval/lab/freeze.json)
pins the data, labels and protocols with LF-normalized hashes. The original
search replay retains its own manifest. The report records the base commit
when available and a hash of the lab, its lock and selected ranking and search
sources. CI checks protected identifiers, source IDs, refusals and critical
misses on a fresh run. Timing and memory vary by machine.

## Saved mail

Hit@5 counts questions returning at least one relevant source in five positions.
The first two columns use 85 answerable questions, including four that need
two sources. The final column counts irrelevant suggestions on 15 questions
with no answer. A candidate is a navigation hint and never evidence of a fact.

| Method | Hit@5 at 80 | Hit@5 at 160 | Paraphrases at 160 / 25 | Sources at 20 / 89 at 160 | Empty queries with hits at 160 / 15 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Exact | 34 | 41 | 0 | 41 | 0 |
| Exact then SQL overlap | 63 | 68 | 8 | 74 | 14 |
| Exact then BM25 | 60 | 66 | 6 | 68 | 13 |
| SQL plus aliases | Unexercised | Unexercised | — | — | — |
| Latent vectors only | 68 | 71 | 11 | 79 | 15 |
| SQL plus latent vectors | 68 | 72 | 12 | 80 | 15 |

The alias dictionary comes from the old 40-question development set.
It triggered on **0 of 100** frozen queries at each preview length.
The unchanged SQL results give no evidence about alias quality.
The offline dense control uses character TF-IDF and 32-component truncated SVD
fit on the indexed text alone. This is a corpus-derived baseline. The two
optional transformer encoders below were unavailable for the recorded run.
Only subject, sender name, address and the 80- or 160-character preview enter
the encoder. A scoped, normalized dot-product scan returns up to 20 candidates.
Fusion preserves the exact prefix, adds `1 / (60 + rank)` per list, removes
duplicates and defers extra matches from the same thread.

At 160 characters, fusion added four top-five hits and lost none against SQL.
The paired 95% interval on the absolute difference was +1.18 to +10.59
percentage points over 2,000 thread-cluster resamples. All 30 identifier and
fragment queries hit. Three of four two-source questions returned both
sources at 20, unchanged from SQL. The process measures setup and indexing
separately. Combined warm p95 adds the measured SQL and vector/fusion
duration per query before taking the percentile. At 160 characters the recorded
Windows run took 384 ms to fit the latent encoder and 71 ms to build the
matrix. SQL p95 was 60 ms and combined p95 was 68 ms. The process peaked
at 184.8 MiB. The 250 ms target, 512 MiB
process budget and 30 s build budget are provisional. This small replay
cannot establish production performance or support default activation.

### Alias coverage and single-source decisions

A separate [12-message mailbox](../scripts/forewit_eval/lab/aliases.json)
contains 14 questions designed to trigger the existing dictionary. A second
AI reviewer supplied [source labels](../scripts/forewit_eval/lab/alias_labels.json)
before scoring, using the sender names, subjects, previews and questions.
All 14 queries triggered an expansion. At 160 characters, SQL found 8 of
9 target sources in five positions. Alias fusion found 9 of 9, but the number
of empty queries with candidates rose from 1 of 5 to 5 of 5. This targeted
diagnostic cannot estimate how often aliases help in a real mailbox.

The dense retriever fills 20 positions for each nonzero query on the
104-message set. All 15 empty queries therefore returned 20 rows at each
length. A separate decision rule selects a source only when exactly one
message matches all original terms or all rewritten terms, across both
sets combined. It ignores partial and vector hits. The evaluator counts
only a correct, sufficient single source as a successful link.

| Data and preview | Correct links | Wrong links | Answerable queries refused | Empty queries refused |
| --- | ---: | ---: | ---: | ---: |
| Frozen, 80 characters | 34 | 0 | 51 / 85 | 15 / 15 |
| Frozen, 160 characters | 41 | 0 | 44 / 85 | 15 / 15 |
| Alias diagnostic, 160 characters | 9 | 0 | 0 / 9 | 5 / 5 |

This rule tests mail navigation. For example, the salary adjustment message
is relevant to “pay raise” without establishing that anyone received a raise.

### Optional local encoders

For a separate test, install the pinned CPU runtime with
`uv sync --project scripts/forewit_eval/lab --locked --extra encoders`.
Supply a trusted local single-file ONNX export and its matching tokenizer
outside the checkout. No code downloads models or loads Python from a model
directory. Each directory contains `model.onnx`, `tokenizer.json` and
`receipt.json`. The receipt requires `model` set to
`sentence-transformers/all-MiniLM-L6-v2` or `intfloat/multilingual-e5-small`,
`revision` set to the 40-character lowercase source commit and fields
`model.onnx` and `tokenizer.json` containing their lowercase SHA-256 digests.
The receipt pins the local inputs for reproducibility. Check the provenance
and license of both files independently.

```shell
uv run --project scripts/forewit_eval/lab --locked --offline --extra encoders python -m scripts.forewit_eval.lab --only retrieval --minilm /path/to/minilm --e5 /path/to/e5
```

Either switch works on its own. Exports must provide `last_hidden_state` with
384 features. The adapter applies masked mean pooling, L2 normalization and
the E5 query or passage prefix. An incomplete or incompatible export leaves
the control results available and reports the failure type. Unit tests cover
the receipt and pooling with synthetic arrays. A real export still needs a
measured run and review before any product integration.

## Shadow triage

[Streams](../scripts/forewit_eval/lab/streams.tsv) contain two consecutive
arrivals for each of 90 synthetic threads. The 30 training threads precede
10 development threads, then 50 test threads. The final set includes ten
threads each for corrections, ambiguous negatives, midnight deadlines,
delivery or ownership, and concurrent changes. Subject, sender, thread and
preview are disjoint across splits. The original labels are author-assigned.
Each four-character label gives action required,
deadline present, tracked change and urgent in that order. `?` masks an
unknown judgment for that head. A tracked change requires an existing open
or waiting task. Urgency is used for evaluation only.

After the measured run, a separate AI reviewer received the 50 holdout
threads in file order, with only the task state, subject and two messages.
The reviewer did not see the existing labels, predictions or scores.
The [independent labels](../scripts/forewit_eval/lab/review.tsv) use the same
first three columns of each label string. The index is one-based within
the holdout. This second reading highlights ambiguous labels.

| Label | Agreements / judgments known to both | Disagreements | Unknown to either |
| --- | ---: | ---: | ---: |
| Action | 95/97 | 2 | 3 |
| Deadline | 98/99 | 1 | 1 |
| Tracked change | 96/97 | 1 | 3 |

The disagreements concern a clarification question, a date correction
phrased as an instruction, whether “before publication” is a deadline,
and a permit reminder mentioning a new cutoff. Sensitivity runs reuse the
same predictions and vary only the scoring labels. A future trial needs
human adjudication and a fresh holdout.

Three L2 logistic classifiers use subject, retained preview, and flags
available at arrival. The inverse regularization strength is chosen separately
on development Brier loss. Holdout scores and future feedback never train
the classifiers. A bounded boost on an in-memory copy uses the strongest
applicable head. A low action score never vetoes a tracked change.

| Head | Positive / judged arrivals | Unknown | Brier loss | Mean predicted probability |
| --- | ---: | ---: | ---: | ---: |
| Action | 24 / 100 | 0 | 0.1359 | 0.2667 |
| Deadline | 34 / 100 | 0 | 0.1749 | 0.2904 |
| Tracked change | 36 / 98 | 2 | 0.1958 | 0.3659 |

Each of 20 arrival windows has five messages and a three-message limit.
Both paths run the product selector with the same synthetic 90-day sender
history, blocked senders, declines, manual choices and carried items.
A useful message has a known positive action, deadline or tracked change.
Precision omits unknown-only messages. Recall denominators exclude messages
outside the review policy.

| Route | Useful / judged picks | Useful per window | Urgent recall | Tracked recall |
| --- | ---: | ---: | ---: | ---: |
| Rules | 41 / 58 | 2.05 | 7 / 14 | 25 / 32 |
| Shadow | 42 / 58 | 2.10 | 7 / 14 | 26 / 32 |

Five selections changed. The one extra known useful pick depends on the
label for “Did you mean the afternoon slot?” The rules selected that message
and the classifier dropped it. Treating the clarification as an action erases
the difference. Resolving unknowns either way gives a range of zero to one
extra useful pick across all 20 windows. The paired 95% intervals below
resample each group of five threads with both arrivals together.

| Scoring labels | Useful picks, rules / shadow | Difference per window, 95% interval | New critical misses |
| --- | ---: | ---: | ---: |
| Original | 41 / 42 | −0.10 to +0.20 | 3 |
| Clarification marked as an action | 42 / 42 | −0.15 to +0.15 | 3 |
| Second review with original urgency | 42 / 42 | −0.15 to +0.15 | 3 |

All three runs missed the 00:25 cutoff (`holdout-12-1`), a cancelled flight
coupled to a hotel check (`holdout-27-1`), and a withdrawn survey with waived
payment (`holdout-44-1`). These losses block promotion even when aggregate
recall matches. **No savings estimate is available.** The 100 arrivals have
100 unique message IDs. The test assigns carried and declined flags by
position to exercise the selector. Measuring reuse requires repeated IDs,
saved decisions and actual authorization and cache checks. No message was
sent, no paid model was used and no desktop profile was modified.
