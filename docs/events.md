# Durable run events

Coding runs persist an ordered, bounded and redacted progress history in the coding SQLite
store. Events are additive to the run, task, edit, approval and decision tables: old databases
upgrade in place through the idempotent `v005_run_events` migration and existing rows are never
rewritten.

## Event envelope and storage

Each row in `coding_run_events` is one event for a run:

| Field | Meaning |
|---|---|
| `run_id` | Coding run id; events may be appended before a run row exists (for example a queued submission or pre-row failure). No foreign key is used. |
| `seq` | Per-run monotonic sequence id starting at 1; assigned atomically with the append and used as the cursor/SSE event id. |
| `event_type` | Stable dotted event type listed below. |
| `payload` | Canonical compact JSON object, already redacted and bounded. |
| `created_at` | UTC ISO-8601 timestamp supplied by the recorder clock. |

The port methods on `OrchidCodingStore` are:

- `append_run_event(run_id, event_type, payload, *, at, retention_limit)` — atomically assigns the
  next per-run `seq`, inserts the row and prunes the oldest rows beyond `retention_limit` in one
  transaction (SQLite `BEGIN IMMEDIATE`).
- `list_run_events(run_id, *, after_seq=0, limit=None)` — ascending sequence order, strictly
  `seq > after_seq`; a cursor replay never duplicates an event.
- `run_event_bounds(run_id)` — returns `(min_seq, max_seq, count)`, or `(0, 0, 0)` when empty.

`RedactingCodingStore` redacts `event_type` and the payload (including mapping keys) on append and
forwards reads. Store tests cover ordering, monotonic ids, replay cursors, retention pruning and
empty bounds.

## Event types

| Group | Event types |
|---|---|
| Lifecycle | `run.queued`, `run.started`, `run.resumed`, `run.paused`, `run.completed`, `run.partial`, `run.failed`, `run.aborted`, `run.cancelled`, `run.error`, `run.deadline` |
| Task attempt | `task.started`, `task.finished` |
| Edits | `edit.proposed`, `edit.applied`, `edit.failed` |
| Verification | `verification.started`, `verification.result` |
| Review | `review.outcome` |
| Approval | `approval.pending`, `approval.decided` |

Terminal lifecycle event types are `run.completed`, `run.partial`, `run.failed`, `run.aborted` and
`run.cancelled`. A paused run emits `run.paused` and stays reattachable; a deadline emits
`run.deadline` followed by a terminal `run.aborted`; cancellation emits `run.cancelled`; an
unexpected or executor error emits `run.error` before the terminal `run.failed`.

Payloads are compact and bounded:

- Run lifecycle events carry `status`, bounded `detail`, `approval_id` for pauses (and
  `report_path` when supplied).
- Task events carry `task_id`, `sequence`, `attempt`, `status`, `verdict`/`verifier_verdict` and
  bounded `detail`.
- Edit events carry `task_id`, repository-relative `path`, `op`, anchor `symbol`/`kind`, bounded
  `rationale`, optional 12-character before/after hash prefixes and `error_code`/`detail` for
  failures. Source bodies and `new_text` are never persisted.
- Verification events carry the command label, bounded argv, `exit_code`, `duration_ms`,
  `timed_out` and a bounded `output_excerpt` (never full raw stdout/stderr).
- Review events carry `task_id`, `attempt`, `decision`, reviewer `model` and bounded `rationale`
  (plus `risk` when available).
- Approval events carry `approval_id`, `kind`, `task_id`, bounded `summary`, `risk`, and for a
  decision `decision`/`remember`.

## Redaction and safe payloads

`orchid_coding.run.events` provides compact builders and `sanitize_event_payload`:

- all strings are secret-redacted through `orchid_coding.security.redaction`, bounded to 500
  characters (with an ellipsis when clipped) and absolute filesystem paths (including worktree
  paths) are reduced to their basename;
- raw model output, full diffs, `new_text`, source/content bodies, prompts/messages, stdout/stderr
  and worktree paths are omitted;
- payloads are restricted to JSON-safe primitives, lists and string-keyed maps (non-finite floats
  are dropped to `null`; unexpected values are converted to bounded text);
- payloads are redacted and bounded again by the store boundary (`RedactingCodingStore`).

Event emission is best effort: `RunEventRecorder.emit` catches and logs append failures and
notifier failures instead of raising, so a broken event sink never changes run outcome, task
ordering, quota accounting or cancellation. No event path calls a model.

## Recorder, notifier and wiring

`RunEventRecorder(store, *, retention_limit=5000, notifier=None, clock=None)` is the service used
by the session, orchestrator, pause manager and facade. `RunEventNotifier` is a one-method
protocol (`async def notify(event)`); `NullRunEventNotifier` is the default no-op and
`InProcessRunEventNotifier` provides an asyncio wake-up seam. The facade composes one recorder with
the configured retention limit and passes it to sessions, orchestrators and `PauseManager`; tests
inject fake recorders/stores/notifiers at those seams. `OrchidCodingRun` emits lifecycle events,
`CodingOrchestrator` emits task/edit/verification/review events, `PauseManager` emits approval
events, and `facade.submit`/`record_submission_failure` emit queued and pre-row failure events.

## Retention, backpressure and cursors

`coding.events.retention_events` (default `5000`, allowed `1..100000`) bounds stored rows per run.
An append assigns the next sequence id and deletes the oldest rows beyond the limit in the same
transaction; sequence ids never decrease or reset, so a pruned history exposes a non-zero
`min_seq`. `coding.events.heartbeat_seconds` (default `15.0`, finite and `> 0`) is the polling
heartbeat interval for event consumers.

Consumers replay with a cursor (`after` / `Last-Event-ID`): rows with `seq > cursor` are returned
once in ascending order. When history has been pruned (`min_seq > 1`) and a cursor is older than
`min_seq - 1`, the missed events cannot be reconstructed and the cursor is explicitly expired
(`cursor_expired`, HTTP `410 Gone` in the optional router contract). A cursor within retention
replays exactly the missed events; a malformed or negative cursor is a validation error. Because
storage is bounded per run, backpressure is a single row cap plus sequential append/prune rather
than unbounded buffering.

## Facade read/watch API

`OrchidCodingAgent.run_events(run_id, *, after=0, limit=None)` returns event envelopes
`{run_id, seq, type, timestamp, payload}` for an existing durable or queued run, in ascending
sequence order with `seq > after`. An absent run is a typed `run_not_found` error; a pre-v2 run
with no rows returns `[]` (no fabricated history). Payloads are already compacted/redacted.

`OrchidCodingAgent.watch_events(run_id, *, after=0, poll_interval=0.25, heartbeat_seconds=None,
sleep=None, event_source=None)` is an async iterator over the same envelopes. It validates the
cursor, yields missed/new events once and stops after a terminal lifecycle event; pre-v2 runs yield
nothing and unknown runs raise `run_not_found`. `sleep` and `event_source` are optional injection
seams for deterministic tests; unknown runs and polling failures surface typed facade errors.
`heartbeat_seconds`, when supplied, caps the poll interval (keepalive comments themselves are an
SSE transport feature; `watch_events` yields event envelopes only).

## SSE endpoint

The optional HTTP router exposes the durable history at:

```text
GET /coding/runs/{run_id}/events
```

- **Auth and tenant visibility:** the same injected auth dependency as the other routes applies
  (`401` without auth or tenant). Unknown or foreign runs return `404`, never `403`. A queued
  in-memory submission for the authenticated tenant returns a `run.queued` event and continues
  streaming until the durable run reaches a terminal event. A closed facade maps to `503`.
- **Pre-v2 fallback:** a durable run with no event rows returns HTTP `200` with
  `text/event-stream` and an empty stream that closes cleanly; no synthetic history is fabricated.
  Callers use the durable run status as the fallback.
- **Cursor:** use the `after` query parameter or the `Last-Event-ID` header with a non-negative
  ASCII integer. If both are present the header wins (and the query value is ignored). Malformed,
  signed or negative values return `422`, as do values above the SQLite signed 64-bit maximum
  (`2^63 - 1`); valid cursors above every emitted sequence are covered cursors. Replay yields only
  `seq > cursor`, exactly once, in ascending order.
- **Retention expiry:** when rows have been pruned (`min_seq > 1`) and the cursor is older than
  `min_seq - 1`, the route returns `410 Gone` with
  `detail: {"code": "cursor_expired", "cursor": <n>, "min_seq": <n>, "max_seq": <n>}`. A cursor at
  `min_seq - 1` is still within retention and replays the retained rows. Cursors with no pruning
  (or cursor `0` before any prune) are accepted.
- **Frames:** each event is a standard SSE frame:

  ```text
  id: <seq>
  event: <type>
  data: <canonical compact envelope JSON>
  ```

  with a blank line after each frame. The envelope carries `run_id`, `seq`, `type`, `timestamp`
  and `payload`.
- **Heartbeats and polling:** while waiting between events the stream emits `: keepalive\n\n`
  every `coding.events.heartbeat_seconds` (default `15.0`). The server polls the configured event
  source/store at a bounded interval; tests can inject an event source, sleep function and clock
  through the router config. No model, Docker or network call is made by the event route.
- **Terminal closure:** `run.completed`, `run.partial`, `run.failed`, `run.aborted` and
  `run.cancelled` close the stream after the terminal frame is flushed. If the run is already
  terminal and the cursor covers all retained events, the stream closes cleanly with no duplicate
  frames. Paused runs remain open/reattachable until a later terminal event.
- **Disconnect and backpressure:** disconnecting cancels the stream generator. History is bounded
  per run by `coding.events.retention_events`; the route reads bounded pages (up to 200 events per
  fetch) from the event source and advances the cursor across pages, so initial replay and polling
  do not load unbounded history at once. Event payloads are already redacted/bounded by the
  recorder/store boundary.

## Configuration

Additive `coding.events` block (old configs validate unchanged):

```yaml
coding:
  events:
    retention_events: 5000
    heartbeat_seconds: 15.0
```

Pre-v2 databases/runs have no event rows; readers return an empty event list and callers use the
durable run status as the explicit no-events fallback without fabricating history.
