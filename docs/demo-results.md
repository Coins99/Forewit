# Forewit synthetic walkthrough and results

The [four-task walkthrough](forewit-two.md), [offline comparisons](evaluation.md)
and [isolated demo](../demo/README.md) use synthetic records. The desktop, demo
and lab have separate entry points. The desktop starts neither of the other two.
No live Gmail or paid model was used.

## What the owner sees

A single reply says “Cancel the slides only. The budget is now due January 11, 2027.”
The desktop verifies and stores two changes with separate excerpts. **What changed?**
compares the saved budget deadline with January 11. Applying that change leaves
the slides decision available. Dismissing the cancellation and undoing the deadline
change restores January 5. The report and invoice keep their dates and revisions.

| Four-task run | Body reads | Scripted analysis calls | Verified cache hits | New proposals |
| --- | ---: | ---: | ---: | ---: |
| First read | 1 | 1 | 0 | 2 |
| Unchanged repeat | 0 | 0 | 1 | 0 |

In the [18-case replay](../tests/integration/test_brief_replay.py), the 17
brief scenarios produced nine matching proposals out of nine emitted and
nine expected. The remaining case verifies two sources after a separate
local review. It confirms the slides deadline without creating an actionable
proposal. There were no wrong targets, obsolete proposals or unapproved task
edits in these checks. They exercise application behavior with scripted candidates.
They cannot measure a real extractor's accuracy.

## Read-only tools

**Keep deterministic routing.** The [Windows run](../demo/results.json) used
`forewit-synthetic-2` and twelve hand-written questions. The offline classifier
chose the correct route for the seven supported lookups and the greeting.
It attempted to route all four unsupported requests. The policy prevented
those calls. The client uses the rules by default.

| Selector | Raw routes correct | Raw refusals correct | Policy overrides | Final answers correct | Verified lookups | Final p95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Rules | 12/12 | 4/4 | 0 | 12/12 | 7/7 | 38.4 ms |
| Naive Bayes | 8/12 | 0/4 | 4 | 12/12 | 7/7 | 70.6 ms |

The [measurement command](../demo/README.md#evidence-and-tool-comparison)
scores raw choices independently. It then runs each question through the guarded
MCP client, checks the complete response and call sequence, and resolves each
citation handle to the expected fixture message. A mismatch fails the run.
Both guarded runs declined all four unsupported requests and made zero extra
calls. The latency covers the guarded question including tool calls, using
in-memory MCP. With twelve samples, the p95 is the maximum. This small check
does not establish generalization or a latency advantage.

The [tool tests](../demo/tests/test_tools.py) add a newer invoice and a similar
identifier. A lookup for INV-704 must still return that invoice with its own
citation. Missing, truncated and ambiguous identifiers require a refusal.
Saved mail search now retrieves mail before looking up related tasks. Task
lists load evidence in batches. A SQLAlchemy statement counter on the two-task
fixture measured the following changes.

| Lookup | Earlier statements | Current statements |
| --- | ---: | ---: |
| Pending list | 34 | 11 |
| Invoice | 43 | 6 |
| Budget deadline | 52 | 22 |
| Slides in Alpha | 62 | 26 |

The pending list, invoice search and Alpha search used the same number of
statements with 2 and 20 tasks in the batch test. The test keeps the number
of proposals fixed and adds 18 tasks linked to the original budget email.

## Rejected approval and lost receipt

Run `python -m forewit_demo.measure` in the [demo environment](../demo/README.md#evidence-and-tool-comparison).
The worker uses the real demo receiver with an injected timeout after its first
commit. A separate Docker smoke test sends two real local webhook submissions
through n8n and checks that the tracker has a single receipt.

| Step | Outbox | Delivery attempts | Tracker effects | Tracker deadline |
| --- | --- | ---: | ---: | --- |
| Owner approves sharing | Queued | 0 | 0 | January 5 |
| Second command uses the old revision | Queued | 0 | 0 | January 5 |
| First receipt is lost | Unknown | 1 | 1 | January 11 |
| Same event reaches the receiver again | Delivered | 2 | 1 | January 11 |

The stale command produced a rejected validation span (13.78 ms), inside a
rejected transaction (42.42 ms) and rejected approval (42.61 ms). These times
overlap. The transaction added no second event. On replay, the receiver recognized
the original event and returned its receipt. This protects one tracker effect
across repeat delivery. The transport can make several attempts.

The local OpenTelemetry collector exports only aggregate measurements in the
run report. It omits message bodies, prompts, identifiers, query text, addresses
and exception details. There is no network exporter by default.

## Remaining human and platform evidence

Manual versus assisted completion time has not been measured. For a paired trial,
alternate which workflow goes first on matched synthetic tasks. Start at the first
read and stop after verifying the final state, including corrections. Record
elapsed seconds, errors, corrections and any unintended effects per pair.
Report paired differences with sample sizes. Keep this separate from software
latency, the owner's multi-day trial and native platform acceptance.

The container exercise ran locally. Cloud deployment is optional and has not
been enabled. The GitHub Actions workflow defines a clean build and smoke tests.
It has no deployment credentials or release job.
