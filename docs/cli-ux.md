# CLI and REPL human output

`orchid coding` keeps two output contracts separate:

- **machine output** (`--json`, `report --output json`) is plain JSON with stable keys and
  never passes through an ANSI renderer;
- **human output** (commands, REPL responses and approval prompts) uses the accessible semantic
  theme documented here. Plain mode (the default on a non-TTY or with `NO_COLOR`) stays
  script-friendly and contains the same information without ANSI sequences.

Command names, exit codes, lane semantics (`ask` read-only, `task` runs), confirmation behavior
and approval answers (`a`/`r`/`e`/`q`) are unchanged.

## Colour controls

Every human-output command accepts `--color auto|always|never`:

`run`, `status`, `show`, `report`, `approve`, `reject`, `abort`, `feedback`, `map`, `quota`,
`memory` (`list`/`approve`/`reject`), `host-tools list`, and `interactive` (including the
no-subcommand form `orchid coding`). `--color` may be placed after the command, at the root before
a subcommand (`orchid coding --color always status RUN_ID`) or before a `memory`/`host-tools`
subcommand; the most specific option wins.

| Setting | Result |
|---|---|
| `--color always` | colour is emitted whenever the command writes human output, even if the stream is not a TTY or `NO_COLOR` is set |
| `--color never` | ANSI sequences are never emitted |
| `--color auto` (default) | plain when `NO_COLOR` is set non-empty or the output stream is not a TTY; colour otherwise |
| `NO_COLOR=1` (any non-empty value) | disables colour under `auto`; does not override `--color always` |
| `--json` / `report --output json` | always plain JSON, regardless of `--color` |

`--color` values are validated before a command runs; an unknown value fails with
`config_invalid` (exit 2). Stream and environment detection is resolved once per command through
the injectable `CliSurfaces` seams, so tests never depend on a real terminal.

## Semantic theme tokens

The theme lives in `orchid_coding.cli.theme` and uses only standard 8-colour ANSI foreground
codes plus bold, never a fixed white or black foreground. Because the terminal's own background
and default foreground supply the contrast base, the palette remains readable on both dark and
light terminal themes without automatic light/dark probing or a UI dependency.

| Token | ANSI style | Non-colour label / symbol | Used for |
|---|---|---|---|
| `heading` | bold cyan | label `heading`, symbol `#` | headings and approval kind |
| `status_completed` | bold green | `completed` / `✓` | completed/submitted/success/active status |
| `status_paused` | bold yellow | `paused` / `⏸` | paused runs |
| `status_failed` | bold red | `failed` / `✗` | failed/partial runs |
| `status_aborted` | bold magenta | `aborted` / `■` | aborted/cancelled runs |
| `warning` | bold yellow | `warning` / `!` | warnings and non-fatal notices |
| `error` | bold red | `error` / `✗` | stable error code + detail lines |
| `risk_low` | green | `low` / `●` | low-risk approvals |
| `risk_medium` | bold yellow | `medium` / `▲` | medium-risk approvals |
| `risk_high` | bold red | `high` / `!!!` | high-risk approvals |
| `diff_add` | green | `add` / `+` | added diff lines |
| `diff_remove` | red | `remove` / `-` | removed diff lines |
| `diff_context` | cyan | `context` / `│` | context and hunk lines |
| `metadata` | cyan | `metadata` / `•` | key-value and metadata lines |
| `prompt` | bold cyan | `prompt` / `>` | interactive prompts and prefixes |
| `success` | bold green | `success` / `✓` | confirmations such as abort/feedback/keep |

### Accessibility choices

- Status, risk and diff meaning is always carried by text labels and/or symbols (`completed`,
  `paused`, `failed`, `aborted`, `low`/`medium`/`high`, diff `+`/`-`/context prefixes) as well as
  tokens, so nothing depends on colour alone.
- The palette deliberately avoids fixed white/black foreground codes (ANSI 30/37/90-97) that
  break on one of dark or light backgrounds. Bold is used for headings and high-attention tokens
  to improve contrast without changing terminal background.
- Diff rendering never strips or rewrites line prefixes: ANSI stripping yields the same unified
  diff text. Plain mode returns the exact original content.
- Approval rendering always shows the approval kind, task id, risk label/symbol, summary,
  proposed edits (file, operation, symbol, anchor kind, rationale) and proposed diff, or explicit
  `(none)`/`(no diff)` markers. Prompts keep the `a/r/e/q` answers.

## REPL help, validation and discovery

The interactive REPL keeps the existing slash commands and adds `/help`:

| Slash command | Usage | Examples |
|---|---|---|
| `/help` | `/help [command]` | `/help`, `/help /task` |
| `/task` | `/task <goal>` | `/task Fix the parser` |
| `/status` | `/status` | `/status` |
| `/diff` | `/diff` | `/diff` |
| `/approvals` | `/approvals` | `/approvals` |
| `/quota` | `/quota` | `/quota` |
| `/workspace` | `/workspace` | `/workspace` |
| `/model` | `/model [planner|implementer|verifier]` | `/model`, `/model implementer` |
| `/resume` | `/resume [run-id]` | `/resume`, `/resume run-1` |
| `/quit` | `/quit` | `/quit` |

- `/help` with no argument lists every slash command with its usage and examples;
  `/help COMMAND` (with or without the leading slash) prints contextual usage and examples.
- An unknown slash command prints a clear message with the known commands and an unambiguous
  closest-match suggestion (`Did you mean /status?`) when one is available. `/help UNKNOWN` uses
  the same message.
- Invalid slash arguments return a concise stable `invalid_argument` message with the accepted
  usage instead of a traceback: `/task` needs a non-empty goal, `/resume` accepts at most one run
  id (and needs one when no run is current), `/model` accepts only
  `planner|implementer|verifier`, and commands with no arguments reject extra arguments.
  `/help` accepts at most one command.
- The shell-escape refusal (`!command`) is unchanged: commands still run only inside a task's
  sandbox or through the declared host-tool policy with approval; there is no shell escape.
- Prompt prefixes are consistent and start with the lane: `[ask] ` or `[task] `, plus the active
  run id when relevant (`[task RUN_ID] `). The prompt helper is testable without a terminal and
  the `input_func` test seam is never altered.

### Stdlib readline completion

Completion is built on Python's standard library `readline` module when it is importable and
standard input appears to be a TTY:

- slash command names complete on the first word (`/ta` → `/task`);
- first arguments complete for `/help` (slash commands) and `/model` (roles);
- repository-relative file paths complete for `/task` arguments and ordinary ask/feedback input;
- completion is skipped deterministically when `readline` is unavailable, the stream is not a
  TTY, or a scripted `input_func` is injected, so tests/CI never depend on a real terminal;
- the previous readline completer and delimiter settings are restored when the session ends;
- no `prompt_toolkit`, Rich, host `orchid-cli` change or new runtime dependency is added.

## Plain, non-TTY and JSON guarantees

- On a non-TTY stream (`--color auto`) or with `NO_COLOR` set non-empty, output contains no ANSI
  escape sequences and retains every status, risk, edit and diff detail.
- `--json` and `report --output json` bypass the render helpers completely: no ANSI, no Rich
  markup, no theme symbols are inserted, and existing JSON keys/records are unchanged.
- Errors render as the stable error code plus concise detail with no traceback; `--json` errors
  remain `{"error": "<code>", "message": "..."}`.

## Human-output migration notes

v2 human output is more consistent and may include semantic symbols or colour (for example
`status: completed ✓` and `risk: high !!!`) and headings/diff lines styled in colour mode. This
is a human-presentation change only:

- scripts that parse machine data should use `--json` or `report --output json`, whose keys and
  exit codes are frozen;
- scripts that assert on human text can pass `--color never` (or set `NO_COLOR`) to get plain
  output without ANSI, while retaining the semantic labels/symbols;
- existing commands, slash commands, lane behavior, approval keys and exit codes are unchanged;
- no new runtime dependency is introduced (no Rich, prompt_toolkit or host CLI import).
