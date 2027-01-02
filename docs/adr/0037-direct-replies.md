# 0037 · Explicit local verification of a direct reply

Forewit can verify a short affirmative reply to an owner's specific deadline question.
The owner must first enable `MAILBRIEF_REPLY_EVIDENCE=true`. After syncing a tracked
conversation, close the desktop and run

```shell
forewit-gmail-diagnostic verify-reply TASK_ID --review
```

Use the task ID from `forewit-gmail-diagnostic actions list`. The command uses the connected
Gmail account silently. It checks the latest pair in a single linked thread. A fresh
thread read requests In-Reply-To in addition to the usual headers. No References chain
is requested. One unique earlier Message-ID must match. Both messages must already
be saved, agree with the fresh metadata and be eligible under current preferences.
Forewit reads at most those two bodies into memory for this review. It checks the
thread again before saving. If either read reports a linked source in the trash,
the card marks coverage partial until sync reconciles the thread. Regular sync
and automatic briefs do none of these extra reads. They keep the existing
Message-ID representation, including punctuation such as `!` or `/`.

The reader accepts a narrow English form such as “Can we move just the Alpha slides to
January 11, 2027?” followed by “Yes, agreed.” A question has to be sent by the owner.
The complete object phrase must identify one task. “Old slides”, “new slides” and
“slides review” are distinct requests. Each message must be a single, complete
plain-text part that matches its short Gmail preview. The owner-sent question is
local context only. Nothing goes to an AI provider. Longer discussions, several possible
tasks, partial text, changed sources or a later reply require manual review.

Migration 0049 records only local references to a task and two cached messages plus
fingerprints for versions and the task and thread state. Migration 0050 retires
earlier confirmations because those reviews could accept ambiguous questions or
partial MIME content. Review the pair again to display it. The new receipt checks
explicit fields for identity, participants, text, sources, revisions and thread
state. Read flags and display names do not change the receipt. No extra mail text or raw
reply headers are retained. The card takes bounded excerpts from existing previews
after verifying those fingerprints. This is read-only context. It cannot apply a change.
Task edits, changes to tracked sources, incomplete refreshes or changed settings can
invalidate it. Disabling the feature hides it. To forget a review use
`forewit-gmail-diagnostic verify-reply TASK_ID --forget` even while disabled, without
connecting. Removing either message, the account or the task also clears the references.
They are included in database backups and cleanup confirmation checks, excluded from
writing exports and cleared on restore.

## Test with synthetic mail

```shell
uv run python -m pytest -q --no-cov tests/integration/test_direct_reply.py tests/integration/test_brief_replay.py
```

The Gmail adapter test starts from a normal tracked-thread refresh using mock HTTP.
It asserts zero body reads at sync, two during local verification and none on the
unchanged refresh. The stream replay requires both citations after reopening the
database. Separate cases check an owner edit during the second metadata read,
duplicate parent IDs, incomplete text, sender exclusions, cache eviction and restore.
