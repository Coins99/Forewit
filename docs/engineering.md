# Engineering tour

Forewit is a personal desktop planner that brings email briefs, tasks, notes and calendar planning into one application. This guide gives a reviewer a route through the code and the decisions behind it.

**Stack:** Python 3.13, PySide6, SQLite, SQLAlchemy, Alembic, Pydantic, httpx and uv. The public product is Forewit; imports, distribution metadata and compatibility commands retain `mailbrief`.

## Architecture at a glance

```mermaid
flowchart LR
    Desktop["PySide6 desktop"] --> Services["Application services"]
    Services --> Storage["SQLite storage"]
    Services --> Ports["Provider interfaces"]
    Ports --> Gmail["Gmail adapter"]
    Ports --> AI["Groq adapter"]
    Services --> Domain["Domain models and validation"]
```

This is a high-level view of the active application, not every module. Gmail is the active mail provider; Microsoft code is retained but dormant. Local AI is experimental and disabled by default.

| Area | Where to look | What to inspect |
| --- | --- | --- |
| Shared models | [domain](../src/mailbrief/domain/) | Typed data and rules passed between layers |
| Provider boundaries | [ports](../src/mailbrief/ports/), [providers](../src/mailbrief/providers/) | Interfaces and external API adapters |
| Workflows | [services](../src/mailbrief/services/) | Sync, ranking, briefs, task and planning operations |
| Persistence | [storage](../src/mailbrief/storage/), [migrations](../migrations/) | SQLite repositories, revisions and additive upgrades |
| Desktop | [ui](../src/mailbrief/ui/) | PySide6 views and interaction |
| Verification | [tests](../tests/), [CI](../.github/workflows/ci.yml) | Fake providers, temporary databases and platform checks |

## Find a feature and its checks

The test paths in the last column can be passed to `uv run python scripts/qa.py area`.
Use the feature guides for behavior and the acceptance run-sheet for owner checks.

| Task | Desktop entry point | Workflow and state | Focused tests |
| --- | --- | --- | --- |
| Browse, search or page through the Inbox | [Inbox panel](../src/mailbrief/ui/inbox/inbox_view.py), opened by [MainWindow](../src/mailbrief/ui/main_window.py) | [Desktop runtime](../src/mailbrief/ui/runtime.py) coordinates paging through the [Inbox service](../src/mailbrief/services/inbox.py). See [Inbox loading](inbox-loading.md). | [Inbox UI](../tests/ui/test_inbox.py), [browsing](../tests/ui/test_inbox_browsing.py), [saved position](../tests/unit/storage/test_inbox_position.py) |
| Generate or review a daily brief | [Run view](../src/mailbrief/ui/run_view.py) or [Gmail diagnostic](../src/mailbrief/diagnostics/gmail.py) | Both use [brief composition](../src/mailbrief/services/brief.py). [Analysis](../src/mailbrief/services/analysis.py) and [digest persistence](../src/mailbrief/services/digest.py) handle validated results. See [AI analysis](ai-analysis.md). | [Brief service](../tests/unit/services/test_brief_service.py), [digest service](../tests/unit/services/test_digest_service.py), [local brief](../tests/unit/services/test_local_brief.py) |
| Edit or complete a task | [Actions view](../src/mailbrief/ui/actions_view.py) and [action detail](../src/mailbrief/ui/action_detail.py) | [Actions service](../src/mailbrief/services/actions.py) owns task operations. [Action storage](../src/mailbrief/storage/actions.py) persists them. See [Actions](m6-actions.md). | [Actions view](../tests/ui/test_actions_view.py), [action storage](../tests/unit/storage/test_actions_storage.py) |
| Open Calendar, plan an event or reserve time | [Calendar view](../src/mailbrief/ui/calendar_view.py) | [Events](../src/mailbrief/services/events.py), [work blocks](../src/mailbrief/services/work_blocks.py) and the [Google Calendar cache](../src/mailbrief/services/google_calendar.py) handle the separate data sources. See [Calendar](calendar.md). | [Calendar UI](../tests/ui/test_calendar.py), [runtime](../tests/ui/test_runtime_calendar.py), [work blocks](../tests/unit/services/test_work_blocks.py) |
| Inspect an Insights chart or edit a dashboard | [Insights view](../src/mailbrief/ui/insights_view.py), through the [desktop backend](../src/mailbrief/ui/insights_backend.py) | [Metrics](../src/mailbrief/services/metrics.py) resolve queries and [dashboards](../src/mailbrief/services/dashboards.py) manage saved layouts. See [Insights](p4-insights.md). | [Insights UI](../tests/ui/test_insights.py), [metric queries](../tests/unit/services/test_metrics.py) |

## Decisions worth reviewing

### Keep planning useful locally

Tasks, notes, events, briefs and preferences are stored locally. Saved briefs and cached metadata remain available offline. Incoming email bodies are prepared in memory rather than kept as a body cache.

Read [SQLite storage](adr/0005-sqlite-local-storage.md) and [data and recovery](m9-durability.md). The latter documents backups, exports and restore behavior, including the acceptance work still required.

### Make AI an explicit boundary

Brief analysis, drafting and task breakdown have their own context and consent rules. Provider output must pass versioned schemas and validation before it becomes an actionable suggestion. The owner applies proposed changes.

Cloud processing uses Groq; local storage does not imply local inference. Experimental local AI is a separate, disabled-by-default path. Read [the structured analysis contract](adr/0009-structured-analysis-contract.md), [AI analysis](ai-analysis.md), [drafting](m7-drafts.md) and [task breakdown](adr/0033-task-breakdown.md).

### Preserve intent through revisions

Changes use revision-aware operations where specified, and stale updates are refused. Retry-safe capture and explicit undo behavior are documented rather than left to UI timing.

Start with [retry-safe task creation](adr/0024-retry-safe-task-creation.md), [work blocks](adr/0028-work-blocks.md) and [task breakdown](adr/0033-task-breakdown.md).

### Keep integration details in adapters

Gmail, Groq and the retained Microsoft integration sit behind shared interfaces. Services work with domain models rather than provider JSON. Credentials use the operating system's vault.

See [Gmail as the active provider](adr/0007-gmail-first-provider.md) and [Groq](adr/0010-groq-ai-provider.md).

## Run and assess the project

[CONTRIBUTING.md](../CONTRIBUTING.md) contains source setup and packaging commands. [The QA guide](qa.md) explains the check runner, coverage gates and verification records.

Automated tests use fake providers and temporary databases; they do not exercise real mailboxes or paid AI. CI covers Windows and macOS. The coverage targets are 80% overall and 90% for every service module.

Owner acceptance, real-account checks, native package checks and recovery scenarios are recorded separately. Read [project status](project-status.md) and [platform acceptance](m5-acceptance.md) before treating any feature as accepted. This tour makes no performance or production-readiness claim.

## Further reading

- [Current agent guide and file map](../AGENTS.md)
- [Architecture decision records](adr/)
- [Today workflow](today.md)
- [Calendar and planning](calendar.md)
- [Search and command palette](search.md)
