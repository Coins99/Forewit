# Forewit

Forewit is a personal desktop app for email briefs, tasks, and daily planning.
It runs on Windows and macOS and turns important
Gmail messages into a short daily brief with summaries, suggested actions and
deadlines. Review the messages you want it to read, then choose whether to send
their prepared text to Groq for AI analysis.

**[Download for Windows (ZIP build)](https://github.com/Coins99/Forewit/actions/workflows/ci.yml)**

Choose the latest successful **main** build and download its Windows artifact.
GitHub sign-in is required. [Download and launch instructions](#windows-download-extract-and-run).

![Forewit showing a daily brief and the selected email](docs/ui/today-redesign-light.png)

The desktop follows the [Today design system](docs/ui-redesign.md), including the visual
verification record and adaptations for existing workflows.

## What you can do

- Review ranked Inbox messages and open the originals in Gmail. The ranking uses Gmail's
  tabs and stars, the senders you mark important and what you picked before
  ([Ranking](docs/ranking.md)).
- See your day at a glance on Today: what's overdue, due or planned, today's events and
  new replies ([Today](docs/today.md)).
- Review separate changes to your tasks from the same reply. Each proposal shows its
  own evidence. Apply or dismiss one without deciding the others.
- Open **Tasks → What changed?** on a mail-linked task to compare the saved deadline
  with a proposed change and inspect its sources. [Direct-reply verification](docs/adr/0037-direct-replies.md)
  is optional and uses no AI.
- Keep track of actions, plans, target dates and follow-up replies.
- Keep your own calendar events beside your open actions' deadlines and target dates,
  and see your Google Calendar there too, read-only ([Calendar](docs/calendar.md)).
- Write local drafts and notes, with optional AI drafting from context you choose.
- Browse saved briefs and cached mail metadata offline.
- Press Ctrl+K (Cmd+K) to go anywhere, start a task or note, or search your actions,
  notes, events and saved mail ([Go to or search](docs/search.md)).
- Set your time zone, sender exclusions and refresh preferences.
- Back up and restore local data, and export your writing.

Gmail is the active mailbox provider, with read-only access. Forewit does not
send mail or change your mailbox; drafts stay local until you copy or export them.
Outlook support is retained in the codebase for later work.

**Status:** this is a personal-use project under development. Features are
implemented, but live-account and packaged-app acceptance checks remain open.
See [project status](docs/project-status.md) for the milestone record and
[platform acceptance](docs/m5-acceptance.md) for outstanding checks.

## Try a four-task replay

With Python 3.13 and uv, run these commands in the repository root.

```shell
uv sync --locked --all-groups
uv run --locked python -m scripts.forewit_eval.walkthrough
```

The [walkthrough](docs/forewit-two.md) uses an isolated database and scripted mail.
One reply changes the budget deadline and cancels the slides. Check both quotes,
apply the budget update, dismiss the cancellation and undo the deadline change.
The report and invoice stay open on their original dates. A warm run reuses the
analysis without reading another body.

- [Saved tasks and evidence](docs/task-evidence.md) covers tomorrow's deadlines,
  direct replies, uncertainty and the read-only card.
- [Offline evaluation](docs/evaluation.md) compares saved-mail search methods and a
  shadow classifier. Desktop ranking and dependencies remain unchanged.
- [Synthetic demo](demo/README.md) runs three read-only MCP tools and a separate
  approval page with a tracker, retries and replay through n8n. [Recorded results](docs/demo-results.md)
  include a stale approval and an acknowledgement lost after a successful delivery.

## Engineering overview

Run `uv run python -m scripts.forewit_eval.walkthrough` to try a
[two-task brief](docs/forewit-two.md) with synthetic messages and a temporary database.
It demonstrates verified reuse, independent decisions, Undo and restart recovery offline.

Forewit combines a **Python 3.13 / PySide6** desktop with **SQLite, SQLAlchemy and Alembic**, provider interfaces, and validated **Pydantic** contracts for optional AI assistance.

| Design decision | Why it matters |
| --- | --- |
| Provider adapters behind shared interfaces | Keeps Gmail, AI and retained Microsoft integrations separate from application workflows |
| Local SQLite persistence and additive migrations | Preserves tasks, notes and plans across upgrades; supports backup and recovery |
| Preview and consent before AI transmission | Lets the owner choose what context leaves the device |
| Revision-aware changes and explicit Apply/Undo workflows | Refuses stale changes and keeps AI proposals under the owner's control |
| Tests with fake providers and temporary databases | Makes behavior repeatable without real accounts or paid AI |

The repository includes Windows/macOS CI, strict type checks, formatting and lint checks, and coverage gates of 80% overall and 90% for each service module. Passing CI does not establish owner acceptance or real-account reliability.

For a guided code review, start with [the engineering tour](docs/engineering.md), then [architecture decisions](docs/adr/) and [the contributor guide](CONTRIBUTING.md). The public product is Forewit; the internal Python package remains `mailbrief`.

## Get started

Forewit retains the internal Python package and distribution name `mailbrief`,
the `MAILBRIEF_*` environment variables, and the existing MailBrief data profile
and OS credential entries. Your saved work and sign-ins do not move or reset.
The preferred source command is `uv run forewit`; the original `mailbrief`,
`mailbrief-gmail-diagnostic`, and `mailbrief-ms-diagnostic` commands remain aliases
for `forewit`, `forewit-gmail-diagnostic`, and `forewit-ms-diagnostic` respectively.
Module commands such as `python -m mailbrief` also remain supported.

### Windows: download, extract and run

1. Open [Forewit's CI builds](https://github.com/Coins99/Forewit/actions/workflows/ci.yml)
   and choose the latest successful run on **main**.
2. Under **Artifacts**, download **Forewit-Windows-onefile-...**. GitHub
   requires you to sign in to download build artifacts.
3. Right-click the downloaded ZIP and choose **Extract All**.
4. Open the extracted folder and double-click **Forewit.exe**. Allow a few
   seconds for the window to appear, then follow the Gmail and AI setup below.

The EXE includes Python and all application dependencies. No separate Python,
uv or Git installation is needed. GitHub's **Code > Download ZIP** contains the
source code; use the build artifact above to get the runnable app.

Windows build artifacts are kept for three days. These are development builds;
when a release is published, it will appear on the
[Releases page](https://github.com/Coins99/Forewit/releases).
The current Windows package targets Windows 11 x64. See
[Windows executable instructions](docs/windows-executable.md) for updates and
saved-data details.

For macOS packages, see [desktop packaging](docs/m5-desktop.md#build-and-check-packages).
To run from source or build your own package, see the [contributor guide](CONTRIBUTING.md).

### Connect Gmail and set up AI

Configured builds let you choose **Sign in with Google** directly and automatically
sync your full current Inbox. The **Inbox** page shows metadata across all received dates;
daily briefs still cover today's mail. Custom OAuth files are optional in these builds.
See [Google sign-in and Inbox](docs/google-signin-inbox.md) for developer configuration
and details. The manual setup below applies to development builds without bundled sign-in.

1. Follow [Gmail setup](docs/gmail-setup.md) to enable the Gmail API and download
   a Google **Desktop app** OAuth client JSON file. Keep that file outside the
   repository in a stable location; Forewit saves its path.
2. Open **Settings** in Forewit, select the OAuth file and save it. Choose
   **Connect Gmail** and complete sign-in in your browser.
3. For AI summaries or drafting, follow [AI setup](docs/ai-analysis.md#setup),
   then save your Groq model and API key in **Settings**. Enable Groq Zero Data
   Retention before sending private mail.
4. Choose **Sync and review**. Select the messages Forewit may read, then
   approve or decline sending their prepared text to Groq.

You can view saved briefs and cached metadata offline. New AI summaries and AI
drafting need a configured Groq key and your approval. Automatic analysis needs
separate explicit permission in the app.

## Your data

New task suggestions need a configured Groq model and API key. Choose **Sync and
review**, select today's messages and review the AI transmission approval. Suggestions
appear in the resulting brief; choose **Accept** to add one to Actions. Inbox and
Calendar sync alone do not generate AI suggestions. Automatic analysis needs its own
explicit permission in Settings.

Forewit stores cached metadata, saved briefs, actions, drafts, calendar events and
preferences locally in SQLite. Gmail tokens and Groq keys use Windows Credential
Manager or macOS Keychain. Downloaded incoming email bodies are prepared in memory
rather than saved as a body cache.

AI processing happens on Groq's servers. You review the messages or drafting
context and approve sending it; local storage does not make AI processing local. See
[AI analysis and consent](docs/ai-analysis.md) and
[AI drafting](docs/m7-drafts.md) for the data sent in each workflow.
Use **Data** in the sidebar for backup, export and recovery; see
[data and recovery](docs/m9-durability.md).

## Contributing

Bug reports, documentation improvements and focused pull requests are welcome.
See the [contributor guide](CONTRIBUTING.md) for source setup, package builds,
checks and pull request guidance.

## Further reading

- [Desktop usage and keyboard navigation](docs/m5-desktop.md)
- [Actions and plans](docs/m6-actions.md)
- [Manual tasks and activity history](docs/p1-manual-tasks.md)
- [Projects and life areas](docs/p1-projects-life-areas.md)
- [Priorities, tags and filters](docs/p1-priorities-tags.md)
- [Repeating tasks](docs/p1-recurring-tasks.md)
- [Deadlines you set](docs/p1-deadlines.md)
- [Waiting and commitments](docs/p1-waiting.md)
- [Drafts, notes and AI writing](docs/m7-drafts.md)
- [Preferences, brief history and daily operation](docs/m8-daily-operation.md)
- [Project status and milestone documentation](docs/project-status.md)
- [Scope](docs/mvp-scope.md) and [implementation plan](docs/email-implementation-plan.md)
- [Architecture decisions](docs/adr/)
- [Future planner feature inventory](docs/future-feature-inventory.md) and
  [researched implementation plan](docs/future-implementations.md)

## License

Forewit is licensed under the [MIT License](LICENSE). Bundled fonts and icons
have their own notices included with desktop packages.
