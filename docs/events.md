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
