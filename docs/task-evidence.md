# What changed?

In **Tasks**, select a task with linked mail and open **What changed?** next to
**Proposals**. The first card shows the saved status, deadline and task revision.
A following card shows each proposed change and the separate snippets that
support it. Dates without a time keep their calendar day. Timed deadlines
and message timestamps use the owner's zone, including their UTC offset.

Use **Open in Gmail** to inspect a source with a verified Gmail URL.
Close the card and open **Proposals** to apply or dismiss a change. The card
has no editing or sending controls. **Draft → Reply to its email** retains
the separate writing preview and permission step.

## What can be verified

| Situation | What Forewit shows |
| --- | --- |
| Signed out or no eligible linked source | The saved task alone |
| Current proposal and valid support | The proposed value, quoted support and a source link when available |
| No completed thread check, missing or changed support, retraction, or an unreviewed reply at the same time or later | A warning that the saved record remains authoritative |
| Different supported changes for the same task | A conflict warning and the separate evidence |
| A bare “Yes, agreed.” | No inferred deadline. An optional [direct reply review](adr/0037-direct-replies.md) can verify a specific question and answer together. |

An inbox refresh alone cannot certify a thread. A completed thread read
covers the mail available at that check. New mail may arrive later.
The reader checks current exclusions, message identity,
provider, account, thread and relevant proposal revisions. A disconnected
account or unreadable sender rules leave the accepted task available.
Closing the dialog drops the displayed evidence. Refreshing tasks or switching
accounts clears the view. There is no extra background request or model call.

## What is due tomorrow?

Close the desktop before using the diagnostic CLI. It shares the normal
data-directory lock. From a source checkout run

```shell
uv run --locked forewit-gmail-diagnostic actions tomorrow
```

The first list contains saved deadlines on open and waiting tasks. The second
shows pending proposals that would move a deadline onto that date. An existing
deadline that someone proposes moving away stays in the first list until you
apply the change. With several cached mailboxes, supply `--account ADDRESS`
to select one for proposed dates. The command respects the saved time zone.
Use `--timezone America/Toronto` to inspect a different zone. If preferences
are unreadable, the command still lists saved dates, labels proposals unavailable
and uses the system time zone unless one was supplied. This read does
not need OAuth, AI or a live connection.

## Finding supporting mail

Ctrl+K or Cmd+K searches saved records. Related mail is an explicit expansion
after the literal matches. A near match can help find a conversation, but
cannot establish which task changed or which question was answered. Search
Gmail explicitly from the Inbox if the saved messages are incomplete.

## Scope and recovery

The card runs on the existing action and proposal data. The optional reply
review stores only the references and version checks described in
[ADR 0037](adr/0037-direct-replies.md). Migration 0050 clears the optional
confirmations created on 0049 and requires a fresh thread check before
showing checked coverage. Saved tasks and owner decisions remain intact.
Restore also clears confirmations. Keep a pre-upgrade backup and use the
matching release to open a database. Never run a previous executable against
a database already upgraded to a newer schema.

If an unchanged reply disappeared from **Proposals** after a 0049 refresh,
sync the thread and include that reply in the next brief. The app checks the
evidence and current task again. An equivalent pending change can return.
Previously dismissed or applied changes stay decided. Migration alone does
not reissue proposals.

The [synthetic answer prototype](../demo/README.md#evidence-and-tool-comparison)
uses an isolated fixture. It cannot call a desktop provider or inherit permission
from a daily brief.
