# Forewit · two changes from one message

This development milestone covers daily briefs through the first two-event owner workflow.
The desktop and CLI use the same `compose_brief` pipeline. Changes stay local until the owner
chooses an action. The synthetic walkthrough needs no account, OAuth client, model or network
after dependency installation.

## Try it

From the repository root, in the development environment, run

```shell
uv sync --locked --all-groups
uv run python -m scripts.forewit_eval.walkthrough
```

The walkthrough creates a temporary database, seeds four tasks with earlier thread sources
and analyzes one synthetic reply.

> Cancel the slides only. The budget is now due January 11, 2027.

1. Check the supported cancellation and the separate budget deadline. No task changes yet.
2. Reopen the session and repeat. Check that the saved analysis is reused without a body
   read or another model call.
3. Apply the budget deadline. Only the slides decision remains pending.
4. Dismiss the slides cancellation. All four tasks are still open.
5. Undo the budget update. The original January 5 deadline returns. On reopening, the
   budget update is available again and the slides cancellation remains dismissed.
   The report and invoice retain their dates and task revisions. Neither has a proposal.

The bundled provider emits scripted candidates. This exercises persistence, validation,
target selection and owner controls. Model extraction quality needs an independent test.

## Behavior changes

| Area | Behavior | Where to check |
| --- | --- | --- |
| Calendar | The historical Havana 25-hour day remains covered under updated time-zone rules. | Calendar unit tests |
| Selection | The review UI and CLI report eligible, high-ranked arrivals displaced by saved items. Counts on partial sync refer only to checked mail. | Carried selection and automatic refresh tests |
| Sending | A preview binds the approved payloads. A changed identity, grant epoch, cap, preference revision or cancellation invalidates the run. | Brief permission and Groq retry tests |
| Task updates | Up to three independent events can be validated from one message. A targeted object must be supported in a live clause and match an eligible owner task. | ADR 0034 and the stream replay |
| Recovery | A digest and its generation-specific derivation work are written together. Reopening the saved brief retries with local evidence. Stale support requires review. | ADR 0035 and the interrupted-save replay |
| Reuse | A freshly observed, unchanged, fully verified message can skip body preparation. Ambiguous input falls back to a full read. | ADR 0036 and Gmail preflight parity |
| Search | The palette shows a matching excerpt for saved briefs. An explicit related-mail search can add partial matches after the exact matches. | Saved mail diagnostics and palette tests |

## Reproduce the checks

```shell
uv run python scripts/qa.py area tests/integration/test_brief_replay.py tests/integration/test_gmail_preflight.py tests/integration/test_saved_mail_diagnostics.py tests/ui/test_brief_event_cards.py
uv run python -m pytest -q --no-cov --log-cli-level=INFO tests/integration/test_gmail_preflight.py
uv run python -m scripts.forewit_eval.forewit_retrieval_eval --chars 80 --details
uv run python -m scripts.forewit_eval.forewit_retrieval_eval --chars 160 --details
uv run python -m scripts.forewit_eval.frozen_retrieval --details
uv run python scripts/qa.py full
```

The replay drives the 18 stream fixtures in `scripts/forewit_eval/Forewit_Task_Scenarios.json`.
It checks 17 brief scenarios and a separate direct-reply review. A short “Yes, agreed.”
on its own produces no task update. In the last scenario, an explicitly approved
[local review](adr/0037-direct-replies.md) confirms the slides deadline of January 11
from both messages. It appears as read-only evidence. The task and its pending
proposals stay unchanged. For the version 1 fixture, the replay maps the final
target to a confirmation and independently asserts zero pending changes. One
test verifies the fixture version, operations and checksum.
Each checkpoint also simulates an interrupted save and a stale owner edit. Tests use isolated
databases and synthetic providers. They make no changes to a real inbox or task list.

## Repeated instructions

If “Cancel the invoice” and “Cancel INV-76” both unambiguously match the same task,
Forewit offers one cancellation. One owner decision covers both references across
reanalysis, cache reuse and reopening. A disagreement about the action, date or
clock withholds that task for review. A separate clear instruction still gets its
own decision. Run the following checks against the current branch.

```shell
uv run python scripts/qa.py area tests/integration/test_repeated_instructions.py tests/integration/test_reanalysis.py tests/unit/services/test_proposals.py
```

## A and B verification

The original development branch integrated plural storage before the single-change
replay harness. These are retrospective checks using current services. Separate
commits pin the [A tests](https://github.com/Coins99/Forewit/commit/e37d5082e38f21a1c795746b266d4a53b43de7fe)
and [B tests](https://github.com/Coins99/Forewit/commit/422b34d3ee40588dbcdb1a7236da535ad540f7f0).
Both configurations run 16 streams with seven expected active proposals. They check
that both the provider inputs to validation and the stored events stay within the
one-change limit. The two-change case runs separately on the final configuration.

| Check | A with early reuse off | B with early reuse on |
| --- | --- | --- |
| One unchanged message | One body read and one hash hit | No body read and one verified hit |
| Permission revoked before dispatch | Zero requests | Zero requests |
| Interrupted derivation | Recover locally or flag stale edits | Same |
| Source database for backup and restore | 0042 without proofs or plural events | 0043 with proofs and without plural events |

The migration checks start at populated 0040, upgrade to each checkpoint, inspect
the backup, upgrade the original and restore a separate copy. Both copies retain
the old records and valid foreign keys. Restore rotates the grant epoch, disables
automatic sends and clears verification. Restore also clears local direct-reply
receipts. Migration 0050 retires the receipts saved under the earlier verification
rules and resets thread checks. Removing either cached message clears its receipt.

The four-message Gmail test uses `compose_brief`, the Gmail adapter and mock HTTP.
Both paths make five metadata requests cold and six with a tracked thread.
With unchanged mail, A reads four bodies and four MIME parts. B reads neither.
Both skip model calls. Changing one message on B reads one body and one part
and sends just that message. The saved brief, task state and pending offers agree.

```shell
uv run python scripts/qa.py area tests/integration/test_brief_replay.py tests/integration/test_gmail_preflight.py tests/integration/test_thread_refresh.py tests/unit/services/test_brief_permission.py tests/unit/storage/test_migrations.py::test_pre_plural_backup_survives_upgrade_and_restore
```

## Search diagnostics

The 40 authored queries use a development set of 60 synthetic messages. The fixture named
`holdout-10` has been inspected and belongs to development for this experiment.
The separate [frozen comparison](../scripts/forewit_eval/frozen/README.md)
uses 104 new synthetic messages and 100 queries reviewed before scoring.
Both preview lengths preserved every exact result. At 160 characters, SQL overlap
found a relevant message in the first five for 68 of 85 answerable queries,
versus 41 for exact search. It also returned partial results for 14 of 15
unanswerable queries. Keep related search opt-in. The published set is now a
regression fixture. The future private model evaluation in `retrieval.toml`
requires fresh labels.

The original development comparison follows.

| Ranking | Hit at 5, 80 characters | Hit at 5, 160 characters | First, 160 characters |
| --- | ---: | ---: | ---: |
| Exact terms, newest first | 17 | 20 | 20 |
| BM25 alone | 18 | 22 | 21 |
| Exact then BM25 | 27 | 30 | 29 |
| Exact then ranked word overlap | 29 | 32 | 29 |

All cells count queries out of 40. Tests compare the product's ordered list with an
independent SQLite implementation and check the exact prefix for every query. FTS5 is an
in-memory evaluation option behind `RelatedMail`. Its single worker owns a dedicated
read-only connection and a separate temporary index. It rechecks the database version and
file identity, resolves current rows under the same account, and drops obsolete results.
Ordinary palette search starts no worker. Missing FTS5 keeps exact search available.
The desktop offers optional related matches after exact search for up to 10,000 cached
messages on the current account. Larger stores keep exact search and matching excerpts.
Run `uv run python -m scripts.forewit_eval.search_scale` to time the unrestricted service
and compare the cost of preserving the exact prefix.

In a shared Windows run of 24 synthetic queries per size, warm p95 after debounce
was 159, 575 and 1,253 ms for SQL overlap at 10k, 50k and 100k messages. Exact search
alone took 134, 487 and 1,113 ms. The combined exact plus FTS5 estimate was 144, 501 and
1,210 ms. At 50k and 100k, both approaches missed the provisional 250 ms target.
This size guard is a conservative rollout choice based on the tested sample sizes.

Partial lexical matches can be coincidental. These numbers cannot establish semantic
retrieval quality or real-user benefit.

## Rollout and limits

Keep a pre-upgrade backup. Follow the recovery steps in ADR 0035 before changing versions.
Set `MAILBRIEF_AI_EARLY_REUSE=false` and restart to require body preparation before
cache lookup. Ordinary search continues to use the exact path. No embeddings, trained triage
model, automated task edits, multi-message inference, external writes, or background mail
history cursor are enabled by this milestone.

The pull request workflow checks native builds and offline startup on Windows and macOS.
Opt-in real-provider validation and owner acceptance remain separate from this replay.
A message already transmitted to a model cannot be recalled. Changing permission stops
subsequent attempts and rejects unpublished responses.
