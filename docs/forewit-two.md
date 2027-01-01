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

The walkthrough creates a temporary database, seeds two tasks with earlier thread sources
and analyzes one synthetic reply.

> Cancel the slides only. The budget is now due January 11, 2027.

1. Check the supported cancellation and the separate budget deadline. No task changes yet.
2. Reopen the session and repeat. Check that the saved analysis is reused without a body
   read or another model call.
3. Apply the budget deadline. Only the slides decision remains pending.
4. Dismiss the slides cancellation. Both tasks are still open.
5. Undo the budget update. The original January 5 deadline returns. On reopening, the
   budget update is available again and the slides cancellation remains dismissed.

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
uv run python scripts/qa.py full
```

The replay drives the 18 stream fixtures in `scripts/forewit_eval/Forewit_Task_Scenarios.json`.
It checks 17 current targets. The last case requires two-message evidence. The current
assertion is safe abstention on a short reply, with the original positive label left intact
for the next milestone. One test verifies the fixture version, operations and checksum.
Two more simulate failures after saving, including a stale owner edit. Tests use isolated
databases and synthetic providers. They make no changes to a real inbox or task list.

## Search diagnostics

The 40 authored queries use a development set of 60 synthetic messages. The fixture named
`holdout-10` has been inspected and belongs to development for this experiment.
`retrieval.toml` fixes a future evaluation protocol with 100 search queries and 50 task
sequences. The independent set has not been collected, labelled and sealed.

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

Release evidence still needs native platform checks and opt-in real-provider validation.
A message already transmitted to a model cannot be recalled. Changing permission stops
subsequent attempts and rejects unpublished responses.
