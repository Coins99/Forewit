# ADR 0034 — Ground task changes in the current message

Dated 2026-12-31. Proposed for the TWO milestone. This supersedes the
single-signal extraction and urgency-based targeting in ADR 0016.

## Context

A quote can appear inside a refusal or in a previous message. One reply may
also cancel one deliverable and change the due date of another. Matching an
instruction by thread or urgency can offer the wrong change to its owner.

## Decision

Both analysis providers return a list of zero to three candidate changes.
Each change carries its own kind, object, evidence and nullable deadline fields.
Schema version 10 and independent provider prompt versions identify the new
contract. The seven outgoing message fields are unchanged. Task titles and
neighboring messages remain local. The local app processes one email per call,
with an estimated answer allowance of 1,024 tokens for benchmark planning.
Malformed or truncated generations cannot supply actionable changes. If the
prepared email was cut short, leave proposed changes and retractions for
review. The omitted continuation might qualify the instruction.

While the prepared body is in memory, require the object and supporting words
to appear in a live clause. Check polarity, conditional language, quotation,
competing instructions and retractions. Retain a short review reason when a
candidate fails. Dates must be supported by the same clause and agree with
any generated date and clock. Resolve today, tomorrow and an unambiguous
weekday at receipt in the owner's time zone. Accept an ISO day or a written
month, day and year. A move needs a supported destination date. Missing
or ambiguous local clock times and unparsed qualifiers require review.

Reserve event excerpts first. The combined allowance for a body of length
`n` is `max(0, min(600, (4*n - 1)//5))` characters. An object may point
into the event quote, and the event may point into general evidence. Fit
the general evidence, then charge any stored suggestion quotes. A short
message may retain separate source spans for an object and the change.
Keep them separate when displaying them. Never join fragments as a quote.

For each change, consider only eligible, older tasks in the same account
and thread. Require every meaningful term in the supported object, including
identifiers, to match a single task. When several tasks match or several
events target the same task, show a clarification request in the saved brief.
A delivery can satisfy a waiting task. It leaves the owner's separate review
task open. Unmatched or ambiguous events consume no proposal slots.
The existing lifetime limit and explicit owner approval still apply.

## Consequences

The conservative English patterns can miss requests. The brief remains
available for manual review. Earlier scalar analyses remain readable as
history, with no inference of new evidence from an old scalar. A matching
historical record alone cannot authorize a new proposal or a cache hit.
