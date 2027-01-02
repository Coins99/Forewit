# Forewit synthetic demo

This local exercise uses the versioned `two_changes` scenario from the [synthetic fixtures](../scripts/forewit_eval/Forewit_Task_Scenarios.json). A scripted mail provider and scripted candidate extractor feed the desktop briefing, validation and proposal services. The mailbox includes a fictitious internet bill and an instruction in a subject line for the read-only tool tests. There is no OAuth, model download, personal profile, desktop installation or hosted deployment.

## Try the approval flow

Use Docker with Linux containers and recent Docker Compose v2. Run these commands from `demo/`. The initial build downloads Python packages and container images. This exercise uses version 2 of the disposable profile. To keep a previous exercise, stop it and choose a new Compose project name with `-p` for every command. Earlier demo databases are left untouched.

```sh
docker compose build seed
docker compose up -d --wait --wait-timeout 240
```

Open [Review changes](http://127.0.0.1:8817/). Only the API joins the review bridge, with its port published on loopback. The worker, tracker and n8n stay on an internal network with no published ports.

1. Review the budget deadline, January 5 → January 11, 2027. The local target and suggested target both move from unset to January 8. Select **Apply and share**. Only the deadline change goes to the tracker. Watch the status move to **delivered**.
2. Apply the slides update with **Apply locally**. No delivery appears for this decision. Undo it to return the proposal to review.
3. Read the proposed tracker reversal on the delivered budget decision. Only **Undo and approve tracker reversal** creates this second event. The original receipt remains intact.
4. To see cancellation before dispatch, stop the worker with `docker compose stop worker`, apply and share a pending change, then click **Undo** while queued. Start the worker again with `docker compose start worker`. The canceled event stays canceled.

The page refreshes automatically during delivery. Use **Refresh** to check for changes made in another window. Stop the stack with `docker compose down`. The profile and receipts persist. For a new exercise, `docker compose down --volumes` discards this project's **synthetic data**. Avoid binding another stack to the same port.

### Automated demonstration

On a **fresh** stack, `docker compose run --rm --no-deps smoke` approves the budget change, repeats the same command, checks that a stale second command is rejected, waits for a receipt and repeats the approved webhook. Two webhook submissions must produce one tracker effect. This command consumes the budget proposal.

For the read-only MCP server, run `docker compose run --rm --no-deps -T tools` from a stdio MCP client. Verify the container with `uv run --locked python check_image.py`. Each invocation uses its own disposable profile and has no network, approval API connection or mounted profile volume. It exposes `search_saved_mail`, `list_pending_changes` and `get_task_evidence`. Mail and tool outputs are untrusted. The tools cannot perform a write.

## Evidence and tool comparison

Run these commands from `demo/` after the image build. The first command compares
the clients and replays an acknowledgement loss. The second shows the
synthetic facts and asks before displaying the formatted answer.

```sh
docker compose run --rm --no-deps -T --entrypoint /opt/forewit/demo/.venv/bin/python tools -m forewit_demo.measure
docker compose run --rm --no-deps -T --entrypoint /opt/forewit/demo/.venv/bin/python tools -m forewit_demo.measure --preview
```

For local Python on Windows, use PowerShell from `demo/`.

```powershell
$env:PYTHONPATH = "../src;.."
uv run --locked python -m forewit_demo.measure
uv run --locked python -m forewit_demo.measure --preview
```

On macOS or Linux use `PYTHONPATH=../src:.. uv run --locked python -m forewit_demo.measure`.
Run `python -m forewit_demo.tools` in that same environment for a standalone stdio server.

The MCP client allows zero, one or two calls. A greeting needs none. A saved bill
lookup takes one. A task question can use the pending list or an exact mail search,
then retrieve the chosen task by handle and known revision. The client uses
deterministic rules. The offline comparison reports the experimental classifier's
raw choices, policy interventions, final answers and source checks separately.
The selector has no filing, delivery or approval authority. All input
schemas reject extra fields. Handles expire after 120 seconds and belong to one
connection. The server limits lists to eight, responses to 16 KiB and reads to
three seconds. The [measurements](../docs/demo-results.md) use a temporary database
and the real MCP SDK with an in-memory transport.

The answer example formats the saved and proposed values locally after approval.
It sends no mail or facts outside the demo and calls no model. The tests supply
scripted generators for refusal, revocation, invalid citations and stale output.

## Design and failure handling

```mermaid
flowchart LR
  O[Owner review] --> A[FastAPI]
  A --> P[ProposalService]
  P --> S[(Synthetic SQLite)]
  A -->|Same transaction| S
  S -->|Committed outbox| W[Bounded worker]
  W -->|Immutable patch| N[n8n webhook]
  N --> T[Tracker API]
  T --> R[(Task and receipt)]
  M[Read-only MCP] --> E[Evidence and saved search]
  E --> F[(Separate temporary fixture)]
```

| Route | Contract |
| --- | --- |
| `GET /snapshot` | One consistent browser view with offers, history and read-only status. |
| `GET /review` | Current preview with proposal, field, before and after values, local targets, task, revision, profile generation and destination. |
| `POST /apply` | Submit the exact preview, an opaque UUID `command_id` and explicit boolean `share`. Repeating an identical command returns its current decision. Changed or stale input fails. |
| `GET /deliveries` | Open decisions and unresolved deliveries, followed by the latest 30 closed decisions in insertion order. Includes cumulative attempts and available Undo or replay controls. |
| `POST /undo` | Submit generation and command ID. After delivery, include the exact displayed `compensation` under a fresh owner decision. |
| `POST /replay` | Submit generation, event ID and observed cumulative `attempts` after retry exhaustion. Authorizes up to five more attempts for that event. A stale request or conflict cannot be replayed. |

The demo starts an immediate SQLite transaction before validation. A session joined in SQLAlchemy's `rollback_only` mode keeps the existing proposal service's commit inside that physical transaction. A failed outbox insert therefore rolls back the task change and the command. A local decision writes no event. The outbox rechecks the approved patch before dispatch, independent of any later task text.

The worker claims one event under a 30-second lease, commits, then sends through the fixed [n8n workflow](n8n.json). It limits a dispatch to 10 seconds. Failed attempts back off for 2, 4, 8 and 16 seconds before stopping for review after five attempts. Timeouts have unknown outcomes. Resending the identical event allows the receiver to return its recorded decision. A different payload under the same destination and event ID stops for review. A worker interrupted mid-request leaves a lease which expires. Undo waits for reconciliation once an attempt has begun.

A successful delivery and its receipt share one tracker transaction. A separate approved reversal uses a new event ID and the reversed patch. The task cannot be shared again while its reversal is pending. The transport can run more than once. The tested guarantee concerns the number of effects in this tracker.

### Restore and isolation

The demo accepts only its own schema, fixed tasks and synthetic account. The desktop backup and recovery format is unchanged. Each delivery transition rotates a witness outside the SQLite file, kept on a separate Compose volume. A missing or stale witness blocks dispatch. A crash in the narrow interval between replacing the witness and committing SQLite fails closed.

For a synthetic snapshot exercise, stop the API and worker **before** replacing the SQLite database. Restore only a consistent SQLite snapshot. Never copy or restore the authority volume. Run `docker compose run --rm --no-deps seed restore` to assign a fresh generation and quarantine unresolved events, then restart the stack.

**Restored profiles stay read-only across restarts.** The review page shows the saved history, including pending reversals marked as quarantined. The tracker may have received a change after the snapshot. Compare its durable receipts to the restored event IDs before discarding either copy. The tracker can be inspected locally from the running project.

```sh
docker compose exec -T tracker /opt/forewit/demo/.venv/bin/python -c "import sqlite3; db = sqlite3.connect('file:/receiver/synthetic-tracker.sqlite3?mode=ro', uri=True); print(db.execute('SELECT event, payload FROM receipts').fetchall())"
```

To resume the exercise, keep any records you need, then reset the **synthetic profile and tracker together** with `docker compose down --volumes` and `docker compose up -d --wait`. The demo never replays old deliveries or edits the restored snapshot to match the tracker. Its databases have no connection to desktop data.

The [n8n CLI](https://docs.n8n.io/hosting/cli-commands/) imports and publishes the bundled workflow inside the isolated stack. No editor setup or saved connection is required. The demo disables n8n execution data retention and API access logs. OpenTelemetry spans use a fixed operation and outcome vocabulary. No exporter is configured by default.

## Reproduce the fault tests

Python 3.13 and uv are sufficient. These tests use a temporary profile per case and in-process HTTP.

```sh
uv sync --locked --all-groups
uv run --locked python -m pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
```

The [fault suite](tests/test_delivery.py) injects an insertion failure, simultaneous clicks, worker restart, receipt loss after commit, replay conflict, exhausted retries, stale approval, cancellation and restore. The [separate workflow](../.github/workflows/synthetic-demo.yml) exercises a clean container build, actual n8n delivery, duplicate replay and teardown. No deployment credentials are used.
