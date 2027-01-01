# ADR 0035 — Recovering follow-up proposals from a saved brief

2026-12-31 · Implemented on the candidate branch. Live acceptance remains open.

## Decision

A saved brief and the work needed to derive its proposals share a transaction.
An owner can still read the brief if matching fails. Derivation never edits a task.

1. Before asynchronous analysis, capture the provider and account scope, active
   grant IDs and epochs, preference revision, policy version, task IDs and revisions, a digest of each
   thread's source identities and timestamps, and its observation generation and
   coverage. A first-use approval adds the newly issued grant to that snapshot.
2. Each nonempty brief saved with a snapshot gets a fresh generation and a
   pending job on its digest row. The versioned manifest binds each ordered
   member to a message ID, analysis ID, output version and fingerprint. It
   contains no bodies, task titles, credentials or reusable permissions.
   Each message records its current analysis and selected generation. A new
   analysis invalidates the previous selection even if publication is cancelled.
   A newer selection wins across brief dates. The save checks the selection
   revision captured before analysis to reject competing publications.
3. Retry claims the matching pending or failed generation under SQLite's writer
   lock. It rechecks the captured inputs and loads validated local results.
   Only threads represented in the saved items participate. Existing pending
   offers for those messages go on hold as soon as a fresh analysis commits
   or a saved brief selects a cached analysis. The hold lasts until matching
   finishes, even if the run stops before saving the brief. A complete
   mailbox read alone cannot clear a matching hold.
   Proposal writes and completion commit together. The transient running state
   never commits. A completed job retains only the format version and attempt count.
4. Apply, Dismiss and Restore recheck the proposal under a writer lock. The
   original action revision must still be current. Apply also checks the revision
   the owner saw. ORM row versions catch competing writes. Undo needs the exact
   revision produced by Apply. Its returned proposal remains subject to all holds.

## Invalidation

| Observation | Effect |
| --- | --- |
| Task edit, closure or missing original basis | Exclude the pending row from actionable views and refuse Apply. Reloading a view cannot renew the basis. |
| Newer unprocessed reply in the same account and thread | Hold older proposals. Verified unrelated or neutral mail releases its own hold. Independent holds remain. |
| Supported correction, retraction or equal-time conflict | Keep the latest retraction time per account and thread through cache eviction. A tie leaves conflicting proposals on hold, regardless of arrival order. |
| Reply confirms the current deadline | Record its receipt time on the matching task's sources in this thread. Earlier or simultaneous instructions cannot replace the confirmed deadline, even after cache eviction. Other tasks stay independent. |
| Failed, skipped or truncated tracked-thread read | Mark coverage incomplete. A complete read can restore coverage. Absence from an Inbox page proves nothing. |
| Explicit provider discard | Mark affected snapshots unavailable before deletion. Removing an action source also marks coverage incomplete. |
| Ordinary local eviction | Preserve the source snapshot and decisions. Eviction cannot clear an existing hold or supersession. |
| Replaced analysis output | Increment its version and invalidate dependent proposals. Recovery refuses a changed manifest member. |
| Different input for the same account and message | Retire obsolete support when saving new output or linking an alternate cached output. Show a review notice until a replacement is available or decided. |
| Missing account, newly excluded sender, newly recognized owner address or legacy cross-account key collision | Withhold the affected proposal. Never overwrite the other account's decision. |

## Schema and compatibility

The additive chain starts at `20261114_0040`.

| Revision | Change |
| --- | --- |
| `20261231_0041` | Initialize consent epochs at 1 without granting additional authority. |
| `20261231_0042` | Add message review state, output versions, digest jobs and proposal basis, holds and row versions. |
| `20261231_0043` | Add nullable verification to cached analyses. |
| `20261231_0044` | Add ordered, versioned event JSON with parent-local excerpt references. Validate positions, references and deadline fields on read. |
| `20261231_0045` | Add account-scoped thread generation and completeness records. |
| `20261231_0046` | Add the nullable deadline confirmation timestamp to action sources. A confirmation uses no proposal slot and stores no message text. |
| `20270101_0047` | Track analysis selection, message ambiguity, thread retractions, proposal objects and pending matches. |
| `20270101_0048` | Add nullable `repeat_keys` to proposals. Existing rows retain their original evidence and decisions. |

Legacy scalar signals remain readable. They cannot create new proposals.
Older digests have no jobs and legacy pending decisions lack authority to apply.
Each email may propose changes to at most three distinct actions over its lifetime.
Applied and dismissed rows continue to consume slots.

An input change can insert another cache row without replacing the old one.
Preserve an independent proposal only when its original event can be identified
uniquely and its object, exact evidence and typed deadline still agree, including
the time zone. A different extraction limit that yields the same input still
allows exact reuse. Fresh matching may replace a pending row with a new ID
for the same task and effect after a quote change, edit, restore or return
to an earlier output. Preserve independent blockers, decisions and lifetime
slots. A changed deadline or time zone for the same message still requires
manual review. Never reuse an ID to apply a change the owner never saw.

Several independently supported references can lead to the same proposal.
Store one object and quote, plus matching fingerprints for up to two alternate
references. Preserve those fingerprints on an equivalent reanalysis even if
one reference is absent. If new references exceed that bound, withhold the
proposal for review. Applying or dismissing covers the whole group. Replaying
the same change cannot give another task a second chance to claim an alias.
Use the exact object as well as the quote to identify a retained event when
two events share the same supporting phrase.

An applied event remains handled even after the reply becomes a task source.
The other tasks in its thread keep their own offers. Report the number of
new proposals that are actionable after processing the whole batch.

## Recovery and rollback

- A crash before the digest commit leaves the previous brief intact. A crash
  during derivation leaves a retryable job. After a handled failure the worker
  rolls back and records a generation-guarded failure in a separate transaction.
  Reopening the saved brief retries using local data only.
- If any captured input has changed, the job requires review. Refresh the
  affected messages and review a new brief. The guard is conservative across
  the whole job, including unrelated changes to preferences or active grants. It never silently
  substitutes current task revisions. Existing decisions remain independent.
- Restore through the validated backup flow. Restore advances grant epochs,
  disables automatic sends, revokes local consent and clears verification,
  recovery jobs and proposal authority. Recheck permissions and refresh mail
  before relying on new proposals.
- Before rollout, retain a verified backup at the previous schema. To roll
  back, stop writers, preserve the current database separately, and restore
  the matching pre-upgrade backup with the previous build into a separate
  profile. Check the brief and owner decisions before switching profiles.
  Later edits need reconciliation. Test Alembic downgrades only on a disposable
  copy because they discard event support, job provenance and safety holds.
