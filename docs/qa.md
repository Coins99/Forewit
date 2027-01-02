# QA sweep: rules and ledger

## Evidence and demo follow-up

Tests for the post-TWO milestone cover upgrades from 0048 and 0049 to 0050, restore and
receipt invalidation, explicit direct-reply review, scope and coverage changes,
read-only task detail, equal-time replies, changes to applied evidence, and
the zone-aware tomorrow command with unreadable sender settings. A statement
counter compares batched reads of two and twenty tasks. The storage
inventory test checks both the new table and the complete allowlist of its
columns. The recorded [demo trials](demo-results.md) and [offline evaluation](evaluation.md)
use independent environments and synthetic data. The ordinary service coverage
threshold and the desktop dependency lock are unchanged.

A budgeted check of the whole project, fixing as we go. An agent starting a QA or fix
session reads this file first and updates it last. It records what was checked and what
was found. Acceptance stays the owner's: nothing here marks a feature accepted.

## Why it is shaped this way

Measured on 2026-11-12 at `24f6216`: the source is 72,000 lines, half of it `ui/`, and the
tests are 89,000. Reading both once is about two million tokens, and a session holds about
70,000 before its first message. So:

- machines check first (`scripts/qa.py`, then CI);
- a session greps before it reads, and reads whole files only where a bug would cost data
  or privacy;
- the owner checks the UI in the real app, from one run-sheet.

## Rules for every session

1. One slice per fresh session. Its brief is its row under [Slices](#slices). It ends by
   updating this file.
2. Mechanical slices run on Sonnet at medium effort. Deep reads run on Fable at high
   effort, never max.
3. Run tests, lint and types only through `scripts/qa.py`: `changed` after a change, `full`
   before a push, `hotspots` for the least-covered modules. A bare `pytest <path>` prints
   the coverage table for every file and fails the 80% gate, so a direct call needs `-q --no-cov`.
4. Grep, then read a range. Give Glob a folder (`src`, `tests`, `docs`), never the
   repository root. Never read these whole: `src/mailbrief/ui/main_window.py`,
   `src/mailbrief/diagnostics/gmail.py`, `.claude/skills/mailbrief-ui/references/spec.md`,
   `docs/future-implementations.md`, `docs/m8-daily-operation.md`, or a test file over
   1,000 lines.
5. Send independent tool calls together in one message.
6. No subagents, and no `/code-review` above `medium`, unless the owner asks.
7. At most 10 screenshots a session, only of pages the slice touched.
8. Leave package builds, macOS and the full matrix to CI. Read results with
   `gh pr checks`, and a failure with the tail of `gh run view --log-failed`.
9. Work in the main checkout, one session at a time, so every session uses the same
   environment and no two write the same files.

## Budget

Defaults; the owner changes them here.

- At the start and end of a session, note the 5-hour, weekly and per-model percentages and
  the context size in `scratch/qa/usage.md`. That log is local and never committed.
- Start a slice only with 40% or more of the 5-hour window left.
- Stop and hand off (commit, and a "next" note in the slice's row) when the slice has used
  25 points of the 5-hour window or the session passes 250,000 tokens of context.
- QA takes at most half of a week's limit, so feature work still fits.
- Measured on Sonnet at medium effort: Phase 0 cost 3 points of the 5-hour window, slice R
  2 and slice B1 3, each ending near 130,000 tokens of context. The five Sonnet slices left
  (B2, B3, D, E and fix sessions) project to about 15 points in all, so they fit.
- Measured on Fable at high effort: C1 cost 35 points of the 5-hour window and 9 of the
  Fable week, ending at 228,000 tokens of context. That is over the 25-point stop. The owner
  decided on 2026-11-12 to keep E, C5 and C4 all the same. So a deep read starts in a fresh
  5-hour window, reads only its slice's files whole, and greps the helpers they lean on.
- C2, read that way, cost 33 points of the 5-hour window and 9 of the Fable week, ending
  at 210,000 tokens of context: over the 25-point stop again. It stood at 19 points when
  both fixes were committed; the other 14 came across the five-minute wait for `qa.py full`
  and the turns after it, each of which re-reads the whole session. So a deep read should
  start `qa.py full` in a fresh session, or end before it and leave the run to CI.
- C4, ended that way, stood at 22 points of the 5-hour window, 6 of the Fable week and
  218,000 tokens of context when its fix and scan were committed. `qa.py changed` ran
  twice (about a minute each); `qa.py full` was left to CI.
- C5, ended the same way, stood at 21 points of the 5-hour window, 6 of the Fable week
  and 210,000 tokens of context when its fix was committed. `qa.py changed` ran once,
  against a local `main` that was behind, so it chose 38 test paths and took two and a
  half minutes: pass `--base origin/main` when the local `main` hasn't been pulled.
  The owner then had the session go on past the stop: the three findings left open were
  fixed and the helpers left unread were read, in the same session.
- C3 stood at 46 points of the 5-hour window, 11 of the Fable week and 262,000 tokens of
  context when its fixes were committed: over both stops. It began at 113,000 tokens,
  because finding the slice took reading this file from another checkout, and its
  experiments (four scripts, run and rerun) cost more than its reading, which was the
  1,035 lines and six helpers. `qa.py changed` ran twice and `qa.py full` once, in the
  background while this file was written. A slice with experiments needs its own budget.
- The fix session for the seven open findings ran on Opus 5.5 at max effort, continuing the
  session that had explained them to the owner, so it began at 141,000 tokens of context. It
  stood at 14 points of the 5-hour window, 1 of the all-models week and 301,000 tokens of
  context when its fixes were pushed: under the 25-point stop, over the context one.
  `qa.py changed` ran twice (about 40 seconds each); `qa.py full` was left to CI.

## Fixing as we go

- Every finding gets a line under [Findings](#findings).
- Fix it in the same session when a failing test reproduces it and the fix is local: no
  migration, no change to documented behaviour, under about 50 lines. Failing test first,
  then the fix, then `qa.py changed`.
- Otherwise record it and move on. It gets its own short session, briefed by its line.
- Where a doc and the code disagree and it isn't clear which is right, record both
  readings for the owner. Don't guess.
- One branch and draft pull request per slice (`qa/<slice>`), one commit per finding. The
  owner merges after Windows CI. A slice branches from `main`, or from the previous
  slice's head while that one is unmerged.
- This repository is public. A finding that could expose mail, credentials or other
  private data is fixed before it is described here; until then it stays in `scratch/qa/`.
- Never edit an existing migration, weaken an invariant to pass a test, or mark anything
  accepted.

## Setup (Phase 0)

| Step | State |
| --- | --- |
| Checkout on current `main`, branch `chore/qa-tooling`, this file | Done 2026-11-12 |
| `scripts/qa.py` with `tests/unit/test_qa_script.py` | Done 2026-11-12 |
| Baseline: `qa.py full` twice, `hotspots`, and the output size of a bare single-file `pytest` run against `qa.py changed` | Done 2026-11-12 |
| AGENTS.md: this file in the docs table, `qa.py` under Commands | Done 2026-11-12 |
| AGENTS.md: UI-only detail moved into `.claude/skills/mailbrief-ui/references/layout-and-rules.md` (47,505 → 41,407 bytes) | Done 2026-11-12, in PR #113 |

### `scripts/qa.py`

Standard library only. It runs each tool as `sys.executable -m …`, so it works from the
project's environment directly or through `uv run`, and it sets `QT_QPA_PLATFORM=offscreen`
when that is unset.

| Command | Runs |
| --- | --- |
| `changed [--base main]` | Ruff format and lint on the changed files, mypy, then the tests that mirror the changed modules (`src/mailbrief/**/<name>.py` → `tests/**/test_<name>*.py`), the changed test files and `tests/unit/test_source_rules.py`. A module with no mirror falls back to its package's test folder and says so |
| `area <test paths>` | Those tests, in parallel |
| `full` | Ruff, mypy for this platform, `win32` and `darwin`, every test with coverage, then the service gate of `scripts/check_coverage.py` |
| `hotspots [-n 15]` | The least-covered modules in `coverage.xml` |

It prints one `ok` or `FAIL` line per step with its duration, up to 10 failing test IDs
with one message line each (read from `--junitxml`), and the path of the full log under
`scratch/qa/`: about 30 lines at most. Tests run with `--no-cov` except in `full`, where
the coverage table goes to the log. It exits non-zero when a step fails. `hotspots` and
the service gate share one function for the combined statement and branch count.

### Baseline

Measured 2026-11-12 on `chore/qa-tooling` (main at `24f6216` plus the runner), Windows,
`.venv` without the `forewit*` console scripts.

- `qa.py full`: Ruff, mypy (this platform, `win32`, `darwin`) and the service gate pass.
  5,559 tests in about 300 s (309 s and 302 s on two runs), 4 failures, the same 4 both
  times; no flaky test. Report size: 14 lines when four tests fail, 7 when none do.
- The 4 failures are environmental, not findings: `tests/unit/test_branding.py`
  (`test_installed_commands_outside_checkout[forewit-forewit]`,
  `[forewit-gmail-diagnostic-...]`, `[forewit-ms-diagnostic-...]` and
  `test_gmail_aliases_show_the_same_synthetic_preferences`) raise `FileNotFoundError`
  because this `.venv` had only the `mailbrief*` console scripts. After `uv sync --locked
  --all-groups` created the `forewit*` commands, `qa.py area tests/unit/test_branding.py`
  passes (10 tests), so the full run is expected to be clean; it was not repeated. CI was
  never affected.
- Output of one file, `tests/unit/domain/test_intervals.py`: a bare `pytest` prints
  25,157 characters (the coverage table for every file); `qa.py area` prints 28.
- The 15 least-covered modules (combined statements and branches, `qa.py hotspots`):

| Coverage | Module |
| --- | --- |
| 63.9% | `ui/glass/system.py` |
| 66.4% | `ui/calendar_preview.py` |
| 76.1% | `ui/smoke.py` |
| 78.8% | `ui/project_page.py` |
| 81.0% | `diagnostics/metric_smoke.py` |
| 81.4% | `storage/dashboard_validation.py` |
| 82.2% | `providers/local/device.py` |
| 83.0% | `ui/scheduling_view.py` |
| 83.7% | `ui/block_editor.py` |
| 84.1% | `providers/microsoft/cache.py` |
| 84.6% | `ui/upcoming_view.py` |
| 85.1% | `app.py` |
| 86.2% | `storage/types.py` |
| 86.5% | `ui/main_window.py` (695 lines missed) |
| 86.9% | `ui/list_rows.py` |

All services modules meet 90%. Nothing here is below the 80% gate, so slice D, not
new tests, should target the UI modules at the top.

## Slices

In this order: privacy, then data, then durability, then the newest code.

| # | Slice | Method | Reads | Model | State |
| --- | --- | --- | --- | --- | --- |
| R | The owner's run-sheet | One page-by-page checklist, `docs/acceptance-runsheet.md`, from the "Owner acceptance" sections of `p1-*.md`, `p2-*.md`, `p3-calendar.md`, `p3-scheduling-addons.md` and `p4-insights.md`. Each step has an ID and a link back; the live Gmail and Groq checklists are linked, not rewritten. The owner walks it in the real app and sends back failed IDs with one line each | About 15 doc sections | Sonnet | Written 2026-11-12, merged in #113; awaiting the owner's walk. Next: B1 |
| B1 | Invariants: secrets, bodies, what goes to AI | For each AGENTS.md invariant, grep for the test that enforces it and confirm in 30 lines or fewer. A gap gets a test; rules a scan can check go in `tests/unit/test_source_rules.py` | Test names, short ranges | Sonnet | Done 2026-11-12, draft PR #114. Next: C1 (it takes the remaining AI-boundary checks marked "to C1" below) |
| C1 | Deep read: what leaves the machine | `services/analysis.py`, `drafting.py`, `calendar_planning.py`, `consent.py`, `providers/groq/provider.py`. From B1: confirm that summary, action and suggestion text is stripped of control and format characters before it is stored, and that mail content cannot authorize an action | About 2,800 lines | Fable | Done 2026-11-12, draft PR #118 on `qa/c1-ai-boundary`. Two findings fixed, one open (fixed in #126). Next: C2, in a fresh 5-hour window |
| C2 | Deep read: owner-record writes | `services/actions.py`, `storage/actions.py`, `services/recurrence.py`, `services/writes.py` | About 2,600 | Fable | Done 2026-11-12, draft PR #119 on `qa/c2-owner-writes`. Two findings fixed, two open (fixed in #126). Next: C3, in a fresh 5-hour window |
| C3 | Durability | `storage/backup.py`, `recovery.py`, `migrate.py`, `migration_forks.py`, `services/data.py`, `diagnostics/backup.py`, plus a real offline backup, verify and restore round trip and an upgrade from an early revision, on a synthetic database | About 1,050 | Fable | Done 2026-11-13, draft PR #124 on `qa/c3-durability`, from `main`. Three findings fixed, one doc corrected, and the one left open (C3-4) explained in `m9-durability.md`. Next: the rest of D, or E (#123); every deep read is done |
| B2 | Invariants: owner records | As B1: revisions, tags, repeats, deadlines, waiting, checklists, drafts and notes, preferences, receipts, work blocks, Busy/Free, workload, scheduling and Insights | Test names | Sonnet | Done 2026-11-12, draft PR on `qa/b2-owner-records` (stacked on B1). Next: B3 |
| C4 | Deep read: newest code | Scheduling and workload from PRs #107 and #109: `services/scheduling.py`, `domain/scheduling*.py`, `domain/workload.py`, `domain/planning_intervals.py`, `services/availability.py` | About 1,900 | Fable | Done 2026-11-13, draft PR on `qa/c4-scheduling`. Three findings fixed, three open (fixed in #126). It branches from `qa/c1-ai-boundary`, which holds C2: #119 was merged into that branch after #118 reached `main`, so C2 reaches `main` with this pull request. Next: C3 or C5, in a fresh 5-hour window |
| B3 | Invariants: mail and automation | As B1: ranking, brief dates, thread tracking, proposals, outside replies, automatic runs, read-only Gmail, Inbox browsing, Google Calendar | Test names | Sonnet | Done 2026-11-12, branch `qa/b3-mail-automation` (stacked on B2). Next: C2 or D |
| C5 | Deep read: the daily run | `services/brief.py`, `proposals.py`, `threads.py`, `sync.py` | About 1,800 | Fable | Done 2026-11-13, draft PR on `qa/c5-daily-run`, from `main` (#122). Four findings fixed, one open (fixed in #126). Next: C3, in a fresh 5-hour window |
| D | UI, without reading it | The `MAILBRIEF_UI_SHOTS` gallery at 1x in light and dark. For each view added since October (`insights_*`, `scheduling_view`, `date_picker`, the Day view), list its tests by name and add the missing empty, one, many and long-text cases. Fix what the run-sheet reports. From B1: check that every widget showing mail or AI text is plain text (`plain_label`, `wrap_label` or `drawText`), with a test or scan if one can hold it | Test names, 10 images at most | Sonnet with `/mailbrief-ui` | Started 2026-11-13, draft PR #121: the two items B1 handed on (the system's day, plain-text labels). Second part 2026-11-13 on `qa/d-ui-gallery`: the gallery, the cases and five fixes, see [Slice D](#slice-d-the-ui); #125 merged it, and D-7 and D-8 are fixed in #127. Open: the run-sheet fixes, which wait for the owner's failed IDs |
| E | Performance, optional | Re-run the large-profile probe in `p2-workspace.md` and `scripts/benchmark_insights.py`; look only at regressions against the recorded numbers | None | Sonnet | Done 2026-11-13 for the Insights benchmark, on a Mac: no regression, see [Slice E](#slice-e-performance). The p2 probe has no script, so it was not re-run |
| F | Fix session: the open findings | Each finding's line is its brief: failing test first, then the fix, one commit each. The owner took the two decisions (C1-3, C4-3) on 2026-11-13 | The finding lines and short ranges | Opus 5.5 | Done 2026-11-13, draft PR #126 on `qa/open-findings`, from `qa/c3-durability` (#124). C1-3, C2-3, C2-4, C4-3, C4-4, C4-5 and C5-5 fixed; C3-4 explained in `m9-durability.md` on #124. Review of #126 at high effort: eight findings, all fixed. #124 merged on 2026-11-14. Next: the owner merges #126 |

Anything else (the Gmail and Calendar adapters, `domain/`, the repositories, `text/`,
`infra/`) gets a deep read only if `hotspots` or a finding points at it.

Not in the sweep: a deep read of P4 Insights, which has three recorded reviews and PR #111;
splitting `ui/main_window.py`, the largest standing cost of any UI change, which is a
refactor to decide separately; the dormant Microsoft code; live Gmail or Groq checks;
native macOS checks.

## Slice B1: privacy and AI-boundary invariants

Method: test names grepped under `tests/`, the key assertion read in a few lines where the
name was not enough. "Gap closed" means a test was added; tests marked `scan` are in
`tests/unit/test_source_rules.py` and name file and line.

| Invariant | Enforcing test | State |
| --- | --- | --- |
| No log line carries a token, key, headers, body, draft, query, prompt or sender rules | `test_no_log_call_passes_a_token_key_body_query_or_prompt` (scan, AST over every logging call; `len()` of a private name and count-style names pass) | gap closed for named values; an exception's text and a private value under a plain name are not seen |
| Search logs only counts, never the query | `test_a_search_logs_nothing_of_the_query_or_the_titles_it_found` (`test_search.py`; also the refused-limit error) | gap closed |
| Gmail read-only; only the three read-only scopes | `test_the_source_names_only_the_read_only_google_scopes` (scan; also pins `SIGN_IN_SCOPES` and refuses Gmail's full-access scope); `test_a_grant_wider_than_read_only_is_refused_and_never_saved` | gap closed |
| No mailbox or calendar write from the adapters | `test_google_adapters_make_no_writing_request` (scan of the adapters and the shared request code, by method and by verb); `test_metadata_request_is_read_only` | gap closed |
| Timestamps never naive | `test_timestamps_are_never_naive` (scan) | covered by D: the common `datetime` spellings and the system's day (`date.today` called or handed over, `date` imported under another name, Qt's `currentDate`, `currentDateTime`, `currentTime`). D replaced the system's day in `ui/inbox_reader.py`, `ui/action_editor.py` and the date picker's today ring. A naive `datetime(...)` literal is not looked for |
| Provider JSON stays in adapters | `test_core_packages_import_no_network_library` (scan) | partly: no network library outside the adapters. C1 added `test_core_packages_import_no_adapter`: no core package imports an adapter |
| Forbidden dependencies absent | `test_no_forbidden_dependency_is_declared` (scan) | gap closed |
| Only `mail.google.com` links open | `test_open_in_gmail_only_for_gmail_https_links`, `test_open_in_gmail_opens_only_gmail_links`, `test_an_unlinked_draft_says_so_and_only_gmail_links_open`; `test_every_url_open_is_behind_a_link_check` (scan, per function; only the sign-in imports `webbrowser`) | covered, scan added |
| Calendar names its `fields`; no descriptions, locations, guests, conferences | `test_events_request_names_its_fields_and_follows_pages`, `test_calendar_list_request_names_its_fields`; `test_the_field_lists_are_exactly_what_forewit_reads` pins both lists | gap closed |
| Groq sends the seven minimized fields; no response storage | `test_groq_provider.py` (`REQUEST_KEYS`, `"store" not in body`, message keys); `test_analysis_request_enforces_minimized_body_limit`; `test_redirect_cannot_forward_key_or_mail` | covered |
| Drafting sends only ticked parts, with a sized preview and consent first | `test_no_parts_sends_only_the_always_sent_fields`, `test_the_preview_shows_each_chosen_part_and_its_exact_size`, `test_consent_is_recorded_before_the_call` | covered |
| Calendar planning sends only busy Google times, titles and times | `test_only_busy_google_times_are_sent_or_warned_about`, `test_what_is_previewed_and_sent_is_what_the_dialog_shows` | covered |
| Evidence at most 300 and under 80% of the body; none for a one-or-two-character body | `test_validate_candidate_stores_long_evidence_at_most_300_characters`, `..._strictly_under_80_percent`, `test_a_body_too_short_to_quote_stores_no_evidence` | covered |
| No body outside the evidence reaches disk, output or logs | `test_the_body_outside_the_evidence_never_reaches_disk_output_or_logs` | covered |
| AI text stripped of control and format characters | `test_brief_show_prints_no_terminal_control_characters_the_ai_wrote`, `test_a_deadline_phrase_keeps_no_control_character_that_could_move_a_terminal`, `test_normalize_removes_invisible_and_control_characters` | covered for output, phrases and email text; C1 confirmed the storage-side strip (`test_validate_candidate_cleans_text_the_model_wrote_itself`) and added evidence quotes |
| Local mode never falls back to cloud; flag off fails closed | `test_unavailable_local_never_constructs_cloud_or_starts_model`, `test_local_mode_never_enters_cloud_brief_path`, `test_local_twenty_message_brief_never_enters_cloud_and_reuses_cache`, `test_local_ai_requires_explicit_feature_flag`, `test_local_setup_requires_feature_flag` | covered |
| Local setup: HTTPS and listed hosts on every redirect, size and SHA-256, unsafe archive paths | `test_the_download_client_refuses_plain_http_and_unlisted_hosts`, `test_a_redirect_to_an_unlisted_host_stops_setup_before_reaching_it`, `test_wrong_bytes_are_deleted_and_reported_as_a_mismatch`, `test_a_body_longer_than_the_pin_is_a_mismatch`, zip and tar parent-path cases; `test_every_pinned_url_is_https_to_a_listed_host` | covered |
| Local consent separate from cloud; revoke needs no vault | `test_a_grant_is_account_scoped_and_independent_of_cloud`, `test_revoke_needs_no_vault_or_prompt` | covered |
| Sender exclusions enforced by services | `test_excluded_senders_are_never_selected_read_or_sent`, `test_an_excluded_sender_s_email_is_never_offered_or_downloaded` | covered |
| Unreadable preferences fail closed | `test_unreadable_preferences_stop_a_brief_before_gmail_or_groq`, `test_unreadable_preferences_exit_3` | covered |
| Credentials only in the OS vault; keys never printed | `test_the_default_store_uses_the_os_vault`, `test_ai_key_commands_never_print_the_key`, `test_reports_never_keep_the_servers_key_or_the_owners_folders` | covered |
| Mail content never authorizes an action; plain-text widgets | `test_every_label_in_the_ui_is_plain_text_or_an_icon` (scan: each `QLabel` built under `ui`, and each subclass of `QLabel`, is promised plain text or an icon for its own variable) | the model's side is pinned by C1 (`test_an_answer_that_obeys_the_email_still_writes_only_the_analysis_cache`); the labels are covered by D. Not covered: a `QLabel` imported under another name, and the other widgets that read rich text (a message box, a text browser) |
| Draft text never in logs | Covered by the log scan above for drafting's own calls; `test_a_failed_check_after_cancel_is_only_logged` for the UI path | covered |

Only the scans, one search test and two calendar tests were new. Nothing failed, so there
is no B1 finding. A review of the slice tightened the scans; the Briefs page's Open in Gmail
now checks the link in the function that opens it. The log scan reads the message argument too, so an f-string that interpolates a private
name is caught. It checks calls through `logger`, `log`, `logging`, `_logger` and `LOGGER`;
a logger held under another name is not, and a name that hides what it holds is not.

## Slice B2: owner-record invariants

Same method as B1. Tests marked `scan` are in `tests/unit/test_source_rules.py`.

| Invariant | Enforcing test | State |
| --- | --- | --- |
| Every change needs the revision the caller saw; stale saves change nothing | `test_a_stale_revision_conflicts_and_changes_nothing`, `test_a_second_save_from_the_same_revision_conflicts_and_keeps_the_first`, `test_a_stale_screen_changes_no_step`, `test_stale_revisions_and_missing_blocks_are_refused`, `test_a_stale_revision_is_a_conflict` (preferences), `test_stale_save_and_delete_change_nothing` (events), `test_stale_missing_references_and_atomic_failures` (projects) | covered |
| Changes go through ORM objects, never bulk statements | `test_owner_records_change_only_through_orm_objects` (scan of `storage` and `services`; the AI-derived suggestion cache is deliberately outside it) | gap closed for the tables listed in `OWNER_TABLES` (checked to exist; `sqlite_insert(` upserts are seen). A bulk write spelled another way, or on a table not listed, is not |
| Projects and areas: archive, area removal, no new links to an archived project, history snapshots | `test_organization_lifecycle_history_and_recovery`, `test_area_removal_rolls_back_all_detachments`, `test_an_archived_project_takes_no_new_occurrence`, `test_a_note_keeps_its_archived_project_but_takes_no_new_one`; head schema: no key from activity to projects or areas | covered |
| Priority and tags are the owner's; tags share by key and respell on every live task | `test_accepted_suggestions_start_without_priority_or_tags`, `test_a_tag_keeps_the_spelling_other_tasks_use`, `test_respelling_a_tag_respells_it_on_every_live_task`; proposals: `test_applying_and_undoing_leave_the_owner_s_own_fields_alone` | gap closed for proposals. That tags change only through `set_tags` and `respell_tag` is not scanned |
| Repeats: next occurrence from the template, no missed dates, one per series and date, untouched-only withdrawal | `test_completing_makes_the_next_from_the_template`, `test_a_late_completion_skips_the_missed_dates`, `test_an_existing_date_makes_no_second_occurrence`, `test_undo_withdraws_the_untouched_next`, `test_reopening_withdraws_only_an_untouched_next`, `test_a_completing_proposal_moves_a_repeating_task_on` | covered |
| Deadlines: owner sets, email's kept for going back, 2000 to 2099, AI never writes | `test_replacing_the_email_s_deadline_keeps_it_and_the_owner_s_target`, `test_going_back_to_the_email_s_deadline`, `test_a_deadline_outside_2000_to_2099_is_refused`, `test_a_new_deadline_over_the_owner_s_says_so_and_undo_brings_theirs_back`; the proposal test above | covered |
| Waiting: person is the owner's, `waiting_since` set exactly while waiting | `test_the_wait_starts_when_a_task_becomes_someone_else_s_and_ends_with_it`, `test_accepting_a_waiting_suggestion_waits_from_then_and_names_no_one`, `test_a_repeat_keeps_the_person_and_waits_from_when_it_is_made`; proposal test above | covered |
| Checklists: one `edited` revision, no-op makes none, last tick never completes | `test_ticking_a_step_is_one_revision_recorded_as_an_edit`, `test_a_closed_task_s_plan_changes_once_it_is_reopened`, `test_an_added_step_comes_last_and_not_done`, `test_ticking_the_last_step_never_completes_the_task`, `test_a_tick_that_changes_nothing_makes_no_revision` | two gaps closed |
| Drafts and notes: owner-only, no account key, soft delete, 100 versions, notes' project and task links | `test_drafts_survive_message_account_and_action_deletion`, `test_versions_are_pruned_to_the_newest_hundred`, `test_notes_and_messages_refuse_recipients`, `test_set_project_is_one_revision_without_a_version`, `test_only_live_notes_take_links`, `ck_drafts_project_only_for_notes` in the migration tests; head schema: drafts key only to actions and projects | covered |
| Preferences: one revisioned row, fail closed, mode change clears auto-send | `test_a_matching_revision_applies_and_bumps`, `test_changing_analysis_mode_never_reuses_automatic_cloud_permission`, `test_unreadable_preferences_fail_closed_until_reset`, `test_logs_count_rules_but_never_show_them` | covered |
| Retry receipts: atomic with the record, no key to it, survive backup and purge, one command ID | `test_failed_commit_rolls_back_receipt_with_owner_records`, `test_committed_command_cannot_be_reused_with_different_input`, `test_replay_never_restores_or_recreates_removed_task`, `test_receipt_survives_restart_backup_restore_but_is_not_writing`, the note, metric and dashboard equivalents; head schema: no receipt table has a foreign key | covered; that a receipt holds no owner text is not asserted by name |
| Work blocks: never write the task, only live open tasks, overlaps and late deadline only warn | `test_schedule_move_and_unschedule_never_touch_the_task`, `test_only_open_tasks_take_new_or_moved_blocks`, `test_a_block_after_the_deadline_warns_and_moves_nothing`, `test_errors_never_carry_the_task_title`; head schema: blocks key only to actions | covered |
| Busy/Free: shape default, AI keeps it unless the shape changes, all-day busy is a day off | `test_busy_follows_the_shape_unless_chosen`, `test_a_planned_change_keeps_busy_or_free_unless_the_shape_changes`, `test_free_events_never_overlap_and_days_off_always_do`; B1 for what is sent | covered |
| Working hours: one row, unreadable counts as none | `test_unreadable_hours_count_as_none_and_can_be_replaced`, `test_hours_start_unset_and_save_with_their_revision` | covered |
| Workload: read model, no table, not sent to AI | `test_a_day_planned_past_its_time_is_overfilled_until_it_has_passed`, `test_google_makes_a_day_provisional_only_while_it_is_on`. C4 added `test_only_local_planning_code_reads_workload_or_scheduling` (scan: outside the desktop, the readers are exactly a listed set of local modules) | gap closed for what is sent. That nothing stores it is by reading: no table, and the module has no I/O |
| Scheduling: one transaction with receipt, retry-safe apply, Undo only while unchanged, locks | `test_failed_batch_commit_rolls_back_every_block_and_receipt`, `test_tampering_elapsed_and_changed_undo_are_refused`, `test_locked_blocks_refuse_move_unschedule_and_batch_undo` | covered |
| Insights: logs, corrections, revisioned layouts, atomic failures | `test_completion_episodes_event_grouping_and_out_of_range_correction`, `test_starter_retry_revision_and_conflicting_editors`, `test_failed_save_leaves_layout_and_receipt_atomic` | covered; recorded reviews, not re-read |

Four tests and one scan were new; nothing failed, so there is no B2 finding. The names
were read for coverage, not the assertions behind each one beyond the ones listed as new.

## Slice B3: mail and automation invariants

Same method as B1 and B2.

| Invariant | Enforcing test | State |
| --- | --- | --- |
| Ranking is local, deterministic, explained; learns only from the owner's choices | `test_deterministic_sorting_and_tie_breaking`, `test_every_new_reason_reads_as_words`, `test_an_important_sender_ignores_what_was_learned`, `test_a_pick_that_was_not_suggested_is_remembered_and_lifts_its_sender`, `test_include_ids_count_as_a_pick_but_an_automatic_choice_does_not` | covered, except that nothing tests that AI output and analyses are ignored, or that only sender addresses are read |
| Exclusion, decline and limit beat important senders | `test_an_exclusion_wins_over_an_important_address_in_its_domain`, `test_a_decline_after_a_pick_takes_the_wanted_mark_back`, `test_the_limit_caps_automatic_and_reviewed_selection` | covered |
| Only whether `List-Id`, `List-Unsubscribe`, `Precedence` mark bulk mail is kept | `test_list_and_bulk_headers_mark_bulk_mail` (secret-token value, asserts it is not kept), `test_other_headers_are_not_bulk_mail`; `test_the_thread_request_asks_for_metadata_only` only pins the requested headers | covered |
| Brief date: today and seven days back, bounds checked before Gmail, only today's window moves the watermark | `test_today_and_the_previous_seven_days_can_be_briefed`, `test_an_out_of_range_date_fails_before_gmail_or_the_database`, `test_seven_days_back_is_allowed`, the `last_sync` assertion in the past-day brief test | covered |
| Browsing reads one metadata page, never reconciles, never advances the watermark or downloads bodies | `test_one_page_and_metadata_only` (50 and 100), `test_bounded_browsing_preserves_unobserved_cache_and_cancellation`, `test_browsing_a_page_never_advances_the_daily_brief_watermark`; the reader port has no body method | gap closed for the watermark |
| Thread tracking: metadata only, at most 25 threads and 20 messages, today's sync only, Trash and Spam forgotten | `test_the_thread_request_asks_for_metadata_only`, `test_threads_are_deduplicated_most_urgent_first_and_capped`, `test_only_later_messages_are_cached_newest_twenty_with_sent_flagged`, `test_a_past_day_never_checks_threads`, `test_a_cached_reply_gmail_discards_is_forgotten_and_comes_back_if_restored`, `test_a_failed_sync_never_checks_threads` | covered. That no folder or label is listed is true of the code (grep: `labelIds` only filters Inbox browsing) but no test or scan pins it |
| A reply never changes an action; only the owner moves the watermark | `test_a_thread_check_never_changes_the_action`, `test_marking_seen_moves_the_watermark_once` | covered |
| Proposals: at most three per email, none from the owner's own mail, dismissed never return, only the owner applies | B2's proposal tests; `test_at_most_three_actions_most_urgent_first`, `test_the_cap_is_exact_across_apply_dismiss_and_closing`, `test_the_owner_s_own_messages_propose_nothing`, `test_deriving_again_changes_nothing_and_dismissed_proposals_never_return` | covered |
| Outside replies: only today's run, at most three, never the owner's or an excluded sender's, no Gmail call | `test_archived_and_earlier_replies_are_found_newest_first_at_most_three`, `test_the_owner_s_own_mail_is_never_found`, `test_senders_the_owner_excluded_never_use_up_the_three`, `test_only_threads_this_run_read_are_drawn_on` | covered |
| Runs are cumulative: carried messages, drop rules, "ready" counts new ones | the `test_carried.py` set (drops for archived, blocked, declined; ready counts only new) | covered |
| Automatic runs: send nothing without permission, cap, one account, today only, no review, silent-only | `test_without_permission_an_automatic_run_only_checks_and_reports`, `test_it_never_sends_more_than_the_permission_or_messages_per_brief`, `test_granting_one_account_clears_the_other`, `test_an_automatic_run_never_briefs_a_past_day_and_never_contacts_gmail_first`, `test_an_automatic_run_takes_no_review_and_no_choices`, `test_automatic_cli.py` (`--automatic` implies `--silent-only`) | covered |
| Desktop runs coalesce, open no panels, wait during dialogs and other operations | `test_a_refresh_never_opens_a_review_a_consent_panel_or_a_dialog`, `test_a_refresh_waits_while_the_owner_is_in_a_dialog`, `test_a_refresh_waits_a_minute_while_another_operation_runs` | covered |
| Gmail read-only, only the three scopes | B1 | covered |
| Google Calendar: shown calendars only, unticked go with their events, cache out of exports and the cleanup fingerprint | `test_unticked_calendars_go_with_their_events`, `test_a_calendar_sync_between_preview_and_cleanup_keeps_the_preview`, `test_nonrevisioned_cache_changes_invalidate_preview`, `test_the_writing_export_names_no_mail_or_google_calendar_table` (exact allowlist) | gap closed for the export. Not pinned by name: that the cleanup fingerprint leaves out `google_*` tables, and that only shown calendars are cached |
| Calendar failures never prove free time | `test_failed_and_unavailable_calendars_keep_busy_cache_without_proving_free_time` | covered |

Two tests were new; nothing failed, so there is no B3 finding. The daily run's logic
(`brief.py`, `proposals.py`, `threads.py`, `sync.py`) still gets its deep read in C5.

## Slice C1: what leaves the machine

Read whole: `services/analysis.py`, `drafting.py`, `calendar_planning.py`, `consent.py`,
`providers/groq/provider.py`, and the helpers they lean on (`text/matching.py`,
`domain/analysis.py`, `domain/calendar_planning.py`, the request models of
`domain/drafting.py`, the cleaning functions of `text/prepare.py`, deadline resolution, and
the two consent repositories).

| Checked | Result |
| --- | --- |
| Analysis sends the seven fields, drafting only ticked parts, planning only what the preview lists | Confirmed by reading; each request is built from a model with exactly those fields. Drafting sends the sender's name through `display_name`, which gives none when the name is, or holds, an address |
| Consent is recorded before the call; a decline or cancel sends nothing | Confirmed for drafting and planning. Analysis consent is in `brief.py`: to C5 |
| From B1: summary, action and suggestion text stripped before storage | Covered already by `test_validate_candidate_cleans_text_the_model_wrote_itself`. Evidence quotes were not cleaned: C1-1, fixed |
| From B1: mail content cannot authorize an action | The request has no tools and a reply with tool calls is refused (`test_groq_provider.py`). New: `test_an_answer_that_obeys_the_email_still_writes_only_the_analysis_cache` compares every row of every table around a run, with a task and a consent in place |
| From B1: provider JSON stays in the adapters | New scan `test_core_packages_import_no_adapter`: only local setup imports an adapter module, its manifest and download guard |
| Errors and logs carry codes, counts and request IDs only | Confirmed by reading; Groq's text never reaches an exception |
| The model's calendar changes are checked one by one; notes, Busy/Free and Google events untouched | Confirmed by reading `validate_plan` and `_edit` |

Not read: `brief.py` (where exclusions and analysis consent are enforced), `infra/tasks.py`,
`infra/http_retry.py`, the local provider, and the UI gates.

## Slice C2: owner-record writes

Read whole: `services/actions.py`, `storage/actions.py`, `services/recurrence.py`,
`services/writes.py`. Grepped, with short ranges read: the session factory, the foreign keys
into `actions` in `storage/tables.py`, `remove_task_references`, the tag, person and waiting
helpers and `ActionEdit` in `domain/actions.py`, and the work-block service's entry points.

| Checked | Result |
| --- | --- |
| Every change needs the revision the caller saw and bumps it once | Confirmed by reading: each mutating method goes through `_live` or its own check, then one `touch`. The exceptions are the documented ones: restore, a repeated `accept` or `accept_into`, and a tick that changes nothing. `actions` and `action_series` are also versioned rows, so a stale flush fails. Its message blames the repeat: C2-3 |
| ORM objects only | Confirmed: the four files hold no `update()`, `delete()` or `insert()` statement; decisions, steps, tags and sources are deleted row by row |
| A failed write rolls back completely | Confirmed: every write goes through `commit_once`, which rolls back on any exception, cancellation included |
| Retry receipts | Confirmed: the receipt is added in the creating transaction, holds a hash and IDs only, and a replay returns the current record or refuses a removed one. A concurrent duplicate is recognised only by the receipt key's own constraint |
| Repeats: one next occurrence, from the template, in the closing transaction | Confirmed by reading `follow`: template fields only, one per series and date (deleted ones count), none while a live next one exists |
| Repeats: withdrawn only while untouched | A next occurrence with a work block counted as untouched: C2-1, fixed. Proposal undo withdraws through the same function |
| Deadlines, waiting, checklists | Confirmed by reading `_apply_deadline`, `_set_ownership`, `set_step_done` and `add_step`; nothing but an `ActionEdit` sets the person, and accepting a suggestion sets no priority, tags or person |
| Tags change only through `set_tags` and `respell_tag` | Confirmed (grep). Accepting again a suggestion whose task was deleted skipped the respelling that `restore()` does: C2-2, fixed |
| `history()` is uncapped and includes soft-deleted tasks | Confirmed: `history_rows` has no limit and no deleted filter, and reads the revision as a scalar |

Not read: `services/proposals.py` (it calls `follow` and `withdraw`; to C5), `domain/recurrence.py`
(the date arithmetic), `domain/task_history.py`, `services/deadlines.py`, the rest of
`domain/actions.py` and `storage/tables.py`, the work-block, day-plan, draft and project
services, and the desktop's callers. Test files were read only around the tests added.

## Slice C4: scheduling and workload

Read whole: `services/scheduling.py`, `domain/scheduling.py`, `domain/scheduling_time.py`,
`domain/workload.py`, `domain/planning_intervals.py`, `services/availability.py`, and the
helpers they lean on: `domain/availability.py`, `domain/work_blocks.py`,
`domain/working_hours.py`, `storage/work_blocks.py`, ADR 0031 and the add-ons register.
Read in ranges: `EventService.list_range`, `ScheduledBlock` and `CalendarRange`,
`WorkBlockService._saved`, the conflict section of ADR 0030.

| Checked | Result |
| --- | --- |
| A suggestion never breaks a rule the shared conflict function flags | Confirmed by reading for busy events, buffers, days off, working hours and deadlines: the suggester's obstacles and `conflicts_for` use the same spans. Not for blocks: the suggester left a done task's block out and the conflict rule counted it. C4-1, fixed with C4-2 |
| `conflicts_for` is the one definition | Confirmed: the Calendar (`block_conflicts`), a save's warnings (`WorkBlockService._saved`) and the suggester's repair check all call it. Free time used a different rule for done tasks' blocks: C4-2, fixed |
| Apply: writer reservation, reread, fingerprint, independent check, clock, receipt in the same transaction | Confirmed by reading. The fingerprint covers the request, the zone, every range read (events, blocks with their tasks' state, hours, Google coverage) and each task's revision. The receipt holds IDs, revisions and a hash |
| Undo: bound to its apply receipt and every result's revision; refuses a locked, changed or removed block | Confirmed by reading |
| Replay returns the current blocks or refuses; never recreates | Confirmed by reading `_replay` and `_stored_states` |
| Interval algebra and DST-safe working windows | Read; no finding. `working_window_intervals` inverts wall time per offset period, so a repeated hour counts twice and a skipped one not at all |
| Durations are conserved to the microsecond | Confirmed for blocks up to 12 hours; the verifier's arithmetic is wrong past a day: C4-5 |
| From B2: workload and free time are a read model, never stored, never sent | Confirmed: `domain/workload.py` and `domain/availability.py` do no I/O, no table holds them, and no AI-facing module, adapter or port imports them. New scan in `test_source_rules.py` |
| Working hours save with their revision; the tasks to schedule leave out waiting and done tasks | Confirmed by reading `AvailabilityService` |

Not read: `ui/scheduling_view.py` and the runtime's callers, `storage/working_hours.py`,
`storage/google_calendar.py` (where the knowledge status is worked out),
`storage/day_plans.py`, the rest of `services/work_blocks.py` and `services/events.py`, and
the test files beyond their helpers and the tests named here. `qa.py full` was not run.

A review of #120 at medium effort gave nine findings. Taken: the two places the new
rule for done tasks' blocks had not reached (C4-6); the scan, which read lines and a
hand-kept list of seven files, now parses every module's imports and pins the readers;
two repository methods C2 left without a caller are removed; ADR 0028 says "open
tasks' blocks". Not taken: that `referenced()` should ignore rows the owner never made,
such as a proposal. AGENTS.md lists a proposal among what keeps a next occurrence, and
removing a task that a row still points at would break that row. Also not taken:
working out the referencing tables once at import (it runs only on reopen and undo,
and reading the schema late sees every table), and one import's placement.

## Slice C5: the daily run

Read whole: `services/brief.py`, `proposals.py`, `threads.py`, `sync.py`, and the helpers
they lean on: `ApplicationService` (`services/application.py`), `DigestService`,
`storage/proposals.py`, `storage/inbox_scan.py`. Read in ranges: `review_shortlist`,
`AnalysisPlan.defer_after`, the follow-up check in `services/analysis.py`,
`ActionService._close`, and `upsert_messages`, `reconcile_inbox` and
`get_by_provider_ids` in `storage/repositories.py`.

| Checked | Result |
| --- | --- |
| A brief's date is checked before Gmail is contacted or anything is written | Confirmed: `check_brief_date` runs before the account is connected. Local mode reads the preferences row first, which contacts nothing |
| From C1: analysis consent is recorded before the call; a decline sends nothing; an automatic run never asks | Confirmed: `_consented` grants and commits first-use consent before `execute`; a decline returns before it. An automatic run reads the permission on the active consent for the current disclosure version, and with none returns before any body is downloaded |
| Sender exclusions are enforced in the services | Confirmed: every caller passes the saved rules (grep), local mode reads them from the row itself, and they are applied to the selection, to a review's answer, to outside replies and to carried outside replies |
| Runs through a day are cumulative | Confirmed: carried messages lead the selection and drop out only when blocked, declined, uncached or archived. A manual run can still save a brief without a carried message whose refresh failed, as ADR 0017 says; an automatic or local run saves nothing then |
| A sync commits each page, reconciles only after a complete, error-free enumeration, and only today's window moves the watermark | Confirmed. A full scan finished from a checkpoint also took the Inbox mark off mail cached since it began: C5-1, fixed. A rate-limit wait did not watch Stop: C5-2, fixed |
| The day has one brief, replaced as a whole; nothing usable with a failure keeps the last good one | Confirmed by reading `DigestService.save` and `save_digest`: the brief row and its items are replaced in one transaction, and a carried message is read back through its cached row, so one Gmail discarded is no longer carried. A partial sync that leaves nothing to select is reported as a failed analysis: C5-5 |
| Bodies: a deleted message is unavailable, an unreadable one failed; sign-in, permission and rate-limit errors stop the batch | Confirmed by reading `BodyService`; those errors leave `generate()` as exceptions for the caller, before anything is sent |
| Thread tracking: metadata only, the caps, Trash and Spam forgotten, a failure never fails the sync | Confirmed: `ApplicationService._check_threads` catches every failure and rolls back; rows are deleted through the session; outside replies come only from `read_ids` |
| Outside replies: today's run only, at most three, never the owner's or a blocked sender's | Confirmed by reading `outside_replies` and its caller |
| Proposals: deriving changes no action; at most three actions per email ever; nothing from the owner's own mail; the same kind never returns | Confirmed by reading `derive`. A new deadline with no deadline is turned into no signal before it is stored (`services/analysis.py`), so a proposal can't clear one |
| From C2: a completing proposal moves a repeating task on as Complete does, and Undo withdraws it | Confirmed: `apply` does what `ActionService._close` does (status, time, one revision, activity, `follow`), and `undo_apply` needs the action exactly at the applied revision |

Not read: the rest of `services/ranking.py`, `coverage_line` in `services/history.py`,
the Gmail adapter (its thread reader, and where a body in Trash or Spam is refused), the
desktop's callers, and the test files beyond the tests added and their helpers.
`qa.py changed --base origin/main` passed after the last fix; `qa.py full` was not run.

A review of #122 at medium effort gave eight findings, all taken. The first fix of C5-1
guarded only mail the scan had not listed, applied to the day's sync too, where a clock
set back could shield a message, and left a scan free to resume days later; it is now
as the C5-1 line says. The rate-limit wait has one path, and its tests replace the wait
instead of running a timer. Still by wall clock: the scan's start against the time a
message was cached. A traceback in a log line (`logger.exception`) is not scanned for.

## Slice D: the UI

The first part (#121) is recorded in the B1 table above: the system's day and the
plain-text label scan. This is the second part, on a Mac.

**Gallery.** `MAILBRIEF_UI_SHOTS` over all of `tests/ui` at 1x: 184 images, light and dark.
Seven contact sheets were looked at, each several renders side by side: the Insights page,
the Day view, the planning drawer and hours editor, the metric manager and widget editor,
the chart gallery, and the new cases below. The window, the Today page and the dialogs
outside the newer views were rendered but not looked at.

**Cases.** New tests are in `tests/ui/test_view_cases.py`; the others existed.

| View | Empty | One | Many | Long text |
| --- | --- | --- | --- | --- |
| Insights dashboard (`insights_view.py`) | new: `test_an_empty_dashboard_says_how_to_fill_it` | new: `test_one_widget_is_one_card_and_a_full_dashboard_takes_no_more` | the same test, at the limit of twelve; `test_offline_dashboard_reorder_resize_remove_undo_and_restart` | new: `test_a_long_unbroken_widget_title_never_widens_the_page` |
| Metric manager (`insights_editors.py`) | new: `test_the_manager_says_so_when_there_is_no_metric_to_log` | `test_archive_and_reactivate_work_from_the_manager` | `test_the_observation_list_opens_on_the_newest` (three observations) | new: `test_a_long_unbroken_metric_name_never_widens_the_manager` |
| Chart card (`metric_chart.py`) | `test_empty_data_table_does_not_activate` | `test_labels_under_the_plot_never_touch_and_always_name_the_last` (the labels only, from one bucket to 366) | the same test; `test_chart_gallery` renders a dense chart | `test_every_category_is_named_and_dates_are_never_cut` |
| Planning drawer (`scheduling_view.py`) | new: `test_the_planning_drawer_says_when_no_task_is_found` | `test_review_acknowledgement_lost_response_retry_and_undo` | new: `test_the_planning_drawer_pages_many_tasks_and_keeps_a_long_title_inside` (55 tasks, two pages) | the same test, with 200-character titles |
| Day view (`calendar_grid.py`, `days=1`) | new: `test_an_empty_day_says_so` | new: `test_one_event_takes_the_width_of_its_day` | new: `test_many_events_at_one_time_share_the_day_without_overlapping` | new: `test_a_long_unbroken_event_title_never_widens_the_day` |

Not given cases: the date picker, which has no list and no free text (its seven tests are
in `test_date_picker.py`); the widget editor and the contributing-records dialog, whose
tests are `test_widget_preview_cancel_and_conflict_keep_input`,
`test_a_blank_title_follows_the_metric`,
`test_custom_log_correct_delete_restore_and_stale_details` and
`test_return_or_enter_opens_a_contributing_record_once`.

The empty, many and long cases save light-mode renders (`insights-empty`,
`metric-manager-empty`, `p3-no-tasks`, `p3-many-long`, `calendar-day-empty`, `-many`,
`-long`).

**Run-sheet.** No failed ID has been sent, so nothing was fixed from it.

## Slice E: performance

`python -m scripts.benchmark_insights` (10,000 tasks, 100,000 activity rows, 50,000
observations, twelve widgets), run 2026-11-13 on `origin/main`, on an
Apple M2 (macOS, Python 3.13.15). The recorded numbers in `p4-insights.md` are from a
Windows 11 machine, so this is a different-hardware check, not a like-for-like one.

| Measure | Recorded (Windows) | Now (M2) |
| --- | ---: | ---: |
| First usable card | 0.155 s | 0.082 s |
| Twelve-widget cold dashboard | 9.446 s | 4.378 s |
| Warm median / worst | 9.087 / 9.541 s | 4.393 / 4.433 s |
| First detail page | 2.794 s | 1.653 s |
| Peak process memory | 655.7 MB | 735.5 MB |
| Qt timer p95 / worst | 0.056 / 0.652 s | 0.082 / 0.484 s |

No regression: time is about half the recorded figure. Memory is 12% higher and the timer
p95 is higher, which fits a different OS allocator and a 10 ms timer on a busy machine, but
only a Windows re-run can settle it. The three samples still do not make a stable p95.

Not done: the large-profile probe in `p2-workspace.md` (Today summary, search, note
commit). It has no script in the repository, only recorded results, so it cannot be
re-run until one is written. That is a small follow-up.

## Slice C3: durability

Read whole: `storage/backup.py`, `recovery.py`, `migrate.py`, `migration_forks.py`,
`services/data.py`, `diagnostics/backup.py`, and the helpers they lean on:
`domain/backup.py`, `infra/files.py`, `infra/data_lock.py`, `migrations/env.py`,
`storage/types.py`, `storage/database.py`, and `docs/m9-durability.md`. Run on macOS,
on synthetic data only: the database the package scenario makes (`--smoke-test-dir`),
with that scenario's metrics and a few rows added by hand, 28 tables holding rows.

| Checked | Result |
| --- | --- |
| A real offline backup, verify and restore through `python -m mailbrief.diagnostics.backup` | 40 checks, all passed. The backup of a database another client holds open in WAL mode includes the rows still in the WAL and leaves the source as it was; the archive is two members, private (0600), with a matching checksum and no path; an existing archive is refused and kept. Restore to a new folder (a space and an accent in its name) gives a private, self-contained database that passes SQLite's integrity and foreign-key checks, and differs from the source only where restore is meant to: the automatic permission, local consent, the scan checkpoint and Google's cache. Non-ASCII owner text survives |
| Replacing an existing database | Refused without `--replace`, while another SQLite client is open, and while the desktop's lock is held; nothing changes and no pre-restore copy is left. Once closed it succeeds, prints the path of the one pre-restore copy, and that copy holds what was written after the backup |
| Damaged and hostile archives | One flipped byte, a truncated file, an empty file, text, a bare database, an extra member with a parent path, and a checksum that doesn't match are all refused by verify and by restore, with the fixed message, no traceback, no path, and no folder or file left behind |
| The app's own code on the restored database | The ORM reads it; Export all writing gives readable JSON with no mail, account or consent table; all four cleanups preview and apply, and the owner's tasks, notes and events are still there after the account is removed |
| An upgrade from an early revision | Databases at ten revisions from 0001 to 0036, both note branches among them, were filled generically (two rows in every table the filler could satisfy, 5 of 6 tables at 0001 and 28 of 37 at 0036), then upgraded in place and through a backup made at the old revision. Every one reaches the head and passes the full schema check; no table loses a row but Google's cache on restore; the pre-upgrade copy holds the old rows; the old database is untouched by its backup. A workspace-branch database with a project on a draft that is not a note, which the app could not make, fails the upgrade whole and changes nothing |
| An upgrade that stops partway | Not atomic: C3-1, fixed. Then checked by stopping each of the 38 revisions after its last statement, and by ending a real process inside three of them |
| `validate_snapshot`: only the released tables, no trigger or view, one known revision, and at the head the columns, keys, checks and indexes of a freshly migrated database | Confirmed by reading. A database holding both note-branch revisions at once (an upgrade stopped between them) is refused by backup until the upgrade finishes |
| The archive reader: bounded before parsing, two fixed members, no path extracted, sizes and checksum checked while copying | Confirmed by reading and by the hostile archives above. Backups cannot be ZIP64: the snapshot is capped at 1 GiB |
| Restore: staged beside the target, upgraded and checked there, the old database copied before the replace, sidecars refused | Confirmed by reading. A database too damaged to copy refuses replacement, as `m9-durability.md` says |
| Cleanup: the preview is bound to a fingerprint of every table but Google's cache, rechecked under the write lock, deleted through ORM rows in batches | Confirmed by reading; `metric_entry_changes` and work blocks go by the schema's cascades, which the preview counts |
| No column the export or the fingerprint cannot serialize | Confirmed: every column is text, a number, a boolean, a date, a time stamp or JSON |

Not read: the desktop's Data and recovery dialog (`ui/data_view.py`) beyond its error
handling, `storage/metric_validation.py` and `dashboard_validation.py`,
`storage/day_plans.py`, the revisions themselves, `scripts/convert_p3_candidate.py`, and
the test files beyond the tests changed. Not run: Windows (left to CI), a database near
the 1 GiB limit, a full disk, and the owner's real database, which stays the owner's
check in `m9-live-validation.md`.

`qa.py changed --base origin/main` passed after the last fix. `qa.py full` on this Mac:
Ruff, mypy for three platforms and the service gate pass; of 5,611 tests, six fail, none
from this slice. One is the Havana day in `test_calendar.py`, which this Mac's zone data
fails. Five are in the Cocoa run: a keyboard-focus test, which needs the desktop to
activate the test window, and four cases of
`test_day_preview_fits_content_and_recovers_after_resizing`, which fail the same way
with `main`'s `migrations/env.py` put back. CI decides.

## Reply AI and button audit (2026-12-02)

The reported failure was **More > Write with AI** in a brief's inline reply: the
fixed-height card clipped the context and approval controls. The fix moves the same
editor into the existing full dialog, keeping its draft, writing and autosave queue.
Expanding the card was considered; the dialog avoids coordinating two scroll areas
and repeated brief layout changes. D-10 through D-13 record the four fixes.

Regression tests cover light/dark and narrow/desktop reply entry, preview approval,
generation, cancel, failures, history visibility, note-title refresh without reloading
the editor, and metric archive/reactivate through real storage. The session's targeted
suite passed 158 tests before rebasing onto current `main`. On the rebased branch,
`scripts/qa.py full` passed Ruff, mypy for this platform/Windows/macOS, and the service
coverage gate; 5,759 tests passed and nine were skipped.

Native Windows checks used a disposable database, real local services and fake Gmail/
AI boundaries. They exercised tasks, capture, projects, calendar, notes, Insights,
mail, appearance and data-export controls. The reply walkthrough preserved typed text
on cancellation, generated a new version, restored the original and reopened it with
both versions retained. After rebasing, the AI dialog and complete history panel were
rechecked natively. The local audit log has over 350 entries, including navigation and
field focus; that is not a count of unique buttons or a complete button certification.

Authentication is reserved for the owner, as requested. Live provider calls, final
cleanup/restore, conflict-only controls, additional-page pagination and some
record-dependent task/proposal controls remain outside the manual evidence. The new
weekly-review/breakdown controls on current `main` were not part of the earlier audit.
No owner acceptance is claimed. Synthetic databases, exports and the detailed action
log remain untracked under `scratch/manual-button-audit/`.

## PR 137 · TWO completion checks (2027-01-01)

The [TWO walkthrough and checkpoint runs](forewit-two.md) document the
single-change replays with early reuse disabled and enabled, the pre-event
backup and restore checks, and the final two-change flow. The A and B test
commits are retrospective. The original development history does not contain
separate pre-event builds for those two stages.

On [the fixed candidate](https://github.com/Coins99/Forewit/commit/09077a0eac0a9e2f3ec9f8bb5d306b2fd8e64b64),
the focused run of `test_repeated_instructions.py`, `test_supported_events.py`,
`test_proposals.py` and `test_reanalysis.py` passed all 201 tests. The invoice
example yields a single decision in both orders. The tests also exercise a
conflict too long for the excerpt budget, reanalysis that omits one reference,
an unrelated task, and Apply, Dismiss and Undo across sessions. Migration 0048
retains alternate references as bounded fingerprints. Analysis version 11
requires fresh validation before using older cached results for a proposal.

The [frozen search comparison](../scripts/forewit_eval/frozen/README.md)
preserved exact results across 100 new synthetic queries at two preview lengths.
The retrieval and messaging tests use synthetic inputs. This evidence does not
establish live extraction quality or constitute owner acceptance. Check the
Windows and macOS jobs for the exact pull request head before release.

## PR 137 follow-up review (2027-01-01)

Both original regression sets passed unchanged (23 and 21 cases). Additional
tests cover conflicting instructions committed before a cancelled save, a
thread refresh during rematching, and replay after an owner decision.

The Windows offscreen run passed 6,035 tests with nine skips and 26 warnings.
The skips cover platform requirements and a duplicate Completed view render.
Warnings concerned time zones, MSAL deprecations and database connection
cleanup. Combined coverage was 94.63% overall. All 42 service modules cleared
90%. Ruff and mypy passed, including the Windows and macOS type checks.
These results use simulated mail and model responses.

## Findings

One line each: `ID | slice | severity | what is wrong | state`. Severity is high (data
loss, or private data exposed), medium (wrong behaviour) or low (cosmetic, or docs).

- D-10 | D | medium | Inline reply Write with AI clips its context and approval controls inside the fixed-height reply card | fixed on `fix/reply-ai-editor`: move the same editor into the full dialog and reveal each step after layout; preserve writing, draft identity and preview/consent behavior
- D-11 | D | medium | Metric Archive / reactivate passes saved-record fields into the strict editable specification and fails validation | fixed on `fix/reply-ai-editor`: construct `MetricDefinitionSpec` from editable fields; real-storage regression checks archive/reactivate and revisions
- D-12 | D | medium | A note's saved title remains stale in its list until another action refreshes summaries | fixed on `fix/reply-ai-editor`: refresh summaries after autosave without reloading the editor; regression preserves selection, body and draft identity
- D-13 | D | medium | Draft version history and restore confirmation appear below the viewport | fixed on `fix/reply-ai-editor`: reveal history/confirmation after layout, bound list/preview heights and reveal restored text; light/dark visibility regressions and native walkthrough

- R-1 | R | low | `p4-insights.md` cites "eight owner scenarios in the implementation guide", which is not in the repository; the Insights steps come from its behaviour text | open, owner question 1
- R-2 | R | low | `today.md` and `p2-focus.md` put Your day above the brief; `p2-workspace.md` says the full brief lives in Mail | open, owner question 3
- R-3 | R | low | P3 calendar acceptance sections name migrations 0032 and 0033 by branch; the add-ons add 0034 to 0036; `p3-scheduling-addons.md` has no numbered steps | open, owner questions 4 and 5
- R-4 | R | low | P1 estimates and the P2 capture, focus and navigation docs have no numbered acceptance steps; P1 docs say "Actions" for Tasks; steps may predate flat buttons (#108) | open, owner questions 2, 6, 8 and 9
- C1-1 | C1 | low | Evidence, follow-up and suggestion quotes are matched with spacing ignored, so a quote could be stored with carriage returns and separator characters the model wrote between words | fixed in `ada4425`; quotes cached before that are cleaned when read
- C1-2 | C1 | low | A Groq reply that could not be decoded (`httpx.DecodingError`) escaped as an unexpected exception. It is now an unreadable reply, raised at once: Groq has answered, so a retry would only send the mail again | fixed in `488edc6` and its follow-up
- C1-3 | C1 | low | The three Groq prompts tell the model to ignore text claiming to come from "MailBrief"; the product is now Forewit. Changing a prompt means a new prompt version, which empties the analysis cache | fixed in `87c93a4`: the owner chose on 2026-11-13 to name both; the three prompts take new versions
- C2-1 | C2 | high | Reopening a repeating task, or undoing its completion or skip, removed the next occurrence outright while it had no activity, draft or focus place. One the owner had scheduled a work block for still counted, so the block (unscheduled ones too) was deleted with it | fixed in `8d43698`; the check now reads every table that points at a task
- C2-2 | C2 | medium | Accepting again a suggestion whose task was deleted restored the task without the tag respelling `restore()` does, so one tag could read two ways on live tasks. It now restores through the same function, so its history records an undo of the deletion as `restore()`'s does | fixed in `6a50a50`
- C2-3 | C2 | low | `ActionService._write` reports every stale flush as "The repeat changed since it was loaded", though `actions` rows are versioned too: two overlapping writes to one task would blame its repeat. Not reproduced; the write is refused either way | fixed in `b2be3be`: the refusal names the action, which the task and its repeat both belong to. A test that races a second write reproduces it
- C2-4 | C2 | low | `undo_accept_into` checks the revision and the decision but not that the latest change was the addition. Called with the current revision of a task first accepted from that suggestion, it would make the suggestion pending and record an undo of the creation. The desktop only passes what `accept_into` returned. Read, not reproduced | fixed in `a073ef7`: the latest change must also be an addition, made when the suggestion was accepted into the action. A test reproduces it, and the case of a later addition of another email
- C4-1 | C4 | medium | Suggest time reserved only open tasks' blocks, while the shared conflict rule counts an overlap with any block. A suggestion could land on a done task's block; once applied it was flagged, and the task read "Needs schedule repair" until one of the two was moved | fixed with C4-2: the suggester is as it was, and the overlap is no longer a conflict (`d0148da`, which made the block an obstacle instead, was taken back out)
- C4-2 | C4 | low | Free time and conflicts disagree about a done task's block. The free line and the next free time leave it out ("less the time set aside for open tasks", `calendar.md`), so Schedule time… can start on one; the save then warns "Overlaps Task · …", as `test_only_open_blocks_from_today_on_are_checked` pins ("A done task's block still takes its time"). Reproduced. | fixed: the owner decided on 2026-11-13 that a done task's block takes no time, so `conflicts_for` now counts only open tasks' blocks, for the Calendar's marks, a save's warnings and the suggester's repair check alike
- C4-3 | C4 | low | A suggestion starts exactly five minutes after the clock, to the microsecond: reviewed at 09:03:27, it proposes 09:08:27. ADR 0031 asks for "at least five minutes" and `test_today_suggestion_leaves_time_for_review_before_apply` pins the exact start; the Calendar's own next free time steps to the quarter hour. Reproduced | fixed in `4b90f71`: the owner decided on 2026-11-13 that a suggestion starts on the first quarter hour of their clock at least five minutes ahead; ADR 0031 says so
- C4-4 | C4 | low | Without working hours a selected task's future blocks earn no credit (`hours.is_set` in `_snapshot`), so the review counts its whole estimate as uncovered and Suggest time lists fully scheduled tasks as needing time. Nothing can be suggested without hours, so only the figures and the list are affected. Reproduced | fixed in `4cee63e`: a task's future blocks count toward it either way
- C4-5 | C4 | low | `verify_proposal` counts each whole day of a piece as 43,200 seconds, not 86,400. Unreachable while a block lasts at most 12 hours; it would refuse correct proposals if that limit were raised. Read, not reproduced | fixed in `e551141`: it counts whole microseconds. A test builds a 25-hour piece by hand to reach the check
- C4-6 | C4 | medium | After C4-2 the rule that a done task's block takes no time held on one side only: Plan with AI's overlap warnings still named a done task's block, and a done task's own block was still given conflicts, so a selected done task read as needing repair. Found by the review of #120 | fixed: `conflicts_for` gives a done task's block no conflicts, and Plan with AI counts only open tasks' blocks
- C5-1 | C5 | medium | A full Inbox scan that finished from a saved checkpoint marked every cached message it had not listed as out of the Inbox. Mail that arrived after the scan began is on none of its later pages, so a message the day's sync had cached in the meantime left the Inbox page until something cached it again. Reproduced | fixed in `40981d3`: a finished scan changes only what was cached before it began, in both directions, so a message a later sync saw arrive or leave keeps what that sync found, and a checkpoint over a day old is not resumed. The day's sync, which cannot pause, reconciles as before
- C5-2 | C5 | low | A sync that honours a provider's rate-limit wait (up to 60 seconds) sleeps without watching Stop: the cancel is seen only when the next page arrives. Reproduced | fixed in `4881bb6`: the wait ends as soon as the cancel is set
- C5-3 | C5 | low | A local-mode automatic run without local consent reports `ready` as the whole selection, carried messages included, where every other path counts only new ones (`brief.py`, the `locally_allowed` branch). Local AI is experimental. Reproduced | fixed in `cc3bea1`
- C5-4 | C5 | low | Two handlers of a failing progress callback log the exception's text (`sync.py` `emit_progress`, and `application.py` before ranking); the third logs its type. The callbacks are the desktop's own and are handed counts only, so no mail text is known to have reached the log | fixed in `e523b99`: all three log the type. A scan now refuses an exception passed to a log call in its own `except` block (`test_no_log_call_passes_an_exception_s_text`); the two other places that did it log the type too
- C3-1 | C3 | medium | An upgrade that stopped inside a revision could never be retried. SQLite's driver begins a transaction only before it changes rows, so a revision's schema statements were committed one by one, and its version was recorded last: a failure or the process ending in between left columns and tables the recorded version did not have, and every later upgrade failed on them (`duplicate column name`, `table … already exists`). So Forewit could not open its database until the owner put the pre-upgrade copy back by hand, where the in-app help says to retry. Reproduced for 35 of the 38 revisions. No data was lost: the pre-upgrade copy was whole | fixed in `048deb2`: the migration environment begins the transaction, so a revision and its version are committed together or not at all. All 38 revisions now leave nothing behind when stopped
- C3-2 | C3 | low | Restore wrote the time it revoked local consent as `2026-11-13T22:49:56.163861+00:00`, where every other timestamp is stored as `2026-11-13 22:49:56.163861`. The ORM reads both, and nothing compares that column as text today, so nothing misbehaved | fixed in `12bb634`
- C3-3 | C3 | low | The backup command listed the errors it turns into its fixed message. Restoring an old backup runs the revisions on it, and one that failed another way (a `RuntimeError` from the note-column check, reproduced) printed a 68-line traceback. Nothing was replaced and no folder was left | fixed in `9d1487d`: any failure prints the fixed message, as the desktop already does
- C3-4 | C3 | low | A backup of a closed database leaves `forewit.sqlite3-shm` and an empty `forewit.sqlite3-wal` beside it: the read-only connection that takes the snapshot creates them and cannot remove them. They are harmless, the next launch or restore clears them, and restore's sidecar check is not tripped. But `m9-durability.md` tells the owner not to delete sidecar files and to close the clients that left them, and here there is none. Reproduced | fixed in the doc: `m9-durability.md` now says this pair needs no action
- C3-5 | C3 | low | `m9-durability.md` listed eight tables in Export all writing; the export has 22 (`EXPORT_TABLES`, pinned by `test_the_writing_export_names_no_mail_or_google_calendar_table`) | fixed: the doc now describes the 22
- C5-5 | C5 | low | A run whose sync was partial and left nothing to select saves no brief, which is right, but reports `ANALYSIS_FAILED` with the code `ANALYSIS_FAILED`: the owner reads "No message could be analyzed. Review your selection and AI settings." when nothing was sent and the sync's own error code says why. Read, not reproduced | fixed in `3c3cbb2` and the review of #126: with nothing selected it returns `SYNC_FAILED` with the sync's code. `test_incomplete_sync_without_messages_does_not_save_empty_brief` had pinned `analysis_failed` for this case; it now expects `sync_failed`
- D-1 | D | low | The Calendar's legend read "Your events    ? Google Calendar    ? Action dates": a character was lost when the file was saved (`b834c27`) | fixed in `b2e2ab4`; a source rule now refuses a "?" standing alone in a string under `ui`
- D-2 | D | low | An Insights card's caption gave its refresh time in UTC with microseconds ("Refreshed 2026-11-13T23:12:15.785228+00:00") beside the owner's zone | fixed in `527e950`: that zone's time, to the minute, with the zone's abbreviation so the repeated hour when daylight saving ends is told apart
- D-3 | D | low | An Insights dashboard with every widget removed showed only the note about filters | fixed in `2fbf271`
- D-4 | D | low | The metric manager with no custom metric opened on an empty, unlabelled box | fixed in `7b52096`. The placeholder is set only while the list is empty: a combo box that has one stops choosing its first item, which left the manager with no metric chosen
- D-5 | D | low | The planning drawer's empty task list showed only the dates | fixed in `7a8f70a`, and then above the list itself, since in the 680-pixel-high drawer the status line is below the fold. It says when the search or a filter is the reason
- D-6 | D | low | The planning drawer's review is one paragraph of fourteen figures, and its blocks give times as "2026-11-09T09:00+00:00 – 2026-11-09T10:30+00:00". Wording, seen in the render | fixed on `qa/d6-review-text` (the owner decided on 2026-11-14: labelled lines and the app's date and time format): `review_summary` and `block_times` in `scheduling_view.py`, pinned in `tests/ui/test_scheduling.py`
- D-7 | D | low | On a chart with keyboard focus the unit label at the top left of the plot sits under the focus ring's corner. Seen in the render | fixed in c9c92ea (#127): `MetricPlot.unit_rect()` draws it inside the ring, pinned by `test_the_unit_label_clears_the_focus_ring`
- D-8 | D | low | The Insights and chart gallery images (`insights-*`, `widget-editor-*`, `metric-*`) are saved without the scale in their names, so a 2x render overwrites the 1x one | fixed in 3a6a4cd (#127): they use `save_shot`, which adds `-{dpr}x`
- D-9 | D | low | The planning drawer's chooser (range label and date fields) still shows ISO dates, while the review beneath uses the app's format. Found reviewing D-6 (#128) | fixed in `d3c99e9`: the range label is written as the review's first line is. The date fields keep `yyyy-MM-dd`, the typed format of every `DateBox` in the app (`event_editor.py`)
