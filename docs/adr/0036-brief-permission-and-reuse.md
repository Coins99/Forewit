# ADR 0036 · Permissions and verified reuse in daily briefs

2026-12-31

## Decision

Use a run-local permission check for analysis and a separate, durable cache identity.
A verified hit saves body work. It conveys no permission to read an account, invoke a model
or edit a task.

## Sending and publication

- Resolve the account once for shortlist preparation. Match the active provider and
  account ID before further reads. Honor current sender exclusions, automatic limits and
  local-only mode. Zero automatic permission exits before body work.
- Capture preferences and the grant epoch before asking the owner. A first-use approval
  writes a new epoch and checks the preceding committed state through a separate session
  before committing. A revoke and regrant in the same clock tick still changes the epoch.
- Keep an immutable copy of the exact approved requests for this run. Reject additions,
  duplicates and changed content. Retries can use approved subsets. Retries spend
  transport attempts separately from distinct messages.
- Check each call, then use an invocation-local callback after adapter waits and immediately
  before HTTP dispatch. Only the daily analysis operation binds that callback. Drafts and
  scheduling retain their existing contracts. Recheck after each response, before cache
  commit, before progressive display, at digest save and before proposal recovery.
  If another session commits during the permission read, reader cleanup or
  account check, repeat the check once. Stop if the second read also races.
- On interruption, keep previously authorized batches and the preceding saved digest.
  Drop the current response if permission has changed. Revocation cannot retract data
  that was already sent.

## Reuse decision

A run observes positive metadata only after a successful day-page or thread commit.
A checkpoint, a different message in the thread, a stale row, an omitted message or
inconsistent observations cannot prove that an item is unchanged.

A complete body read must agree with the observed revision and label fingerprint.
Missing MIME text, extraction failure and missing revision cannot seed early reuse.
A reproducible configured text limit is part of preparation. A conflict between a
metadata read and a later body read defers that message to a future synchronized run.
A label-only change can still yield an exact input match after fetching the body.
A confirmed Trash or Spam observation for the connected account invalidates
dependent proposals inside the same transaction that removes the cached message.

An interrupted run can leave an archived reply analyzed but unpublished. On a
subsequent thread read, include that result in selection under the same provider,
model, prompt and schema. It still goes through normal permission and reuse checks.

Verification is attached to the analysis row. The first half of the 64-character record
covers account, message, revision, metadata, labels, time-zone rules, preparation version,
character limit, provider, model, prompt, schema, input digest and output version.
The second half covers the version and reconstructed output, including ordered suggestions
and event support. Each half uses 128 bits of SHA-256. This is a consistency check for
local cache data. It offers no protection from a writer able to replace the whole database.

The early lookup hydrates parents and children in bounded queries. The slow lookup shares
its decoder. Both reject damaged output. Exact input matches can fill missing verification
only during the guarded digest transaction, conditional on the observed output version.
Hits and newly prepared messages return to the original order before the send cap,
consent preview and normal batching apply. Never fabricate body text for a hit.

## Observability and rollback

`BriefRunResult.stats` contains counts, bounded miss reasons, optional usage and monotonic
durations. A run-local context discards its observations and message keys on exit.
Diagnostics omit bodies, prompts, terms, identifiers and credentials. Costs, provider
latency and network performance need separate measurement on an opted-in account.

Set `MAILBRIEF_AI_EARLY_REUSE=false` to run the prepare-first path. Retain grant checks,
output validation, scoped identities and the existing exact cache. For storage recovery
see ADR 0035.
