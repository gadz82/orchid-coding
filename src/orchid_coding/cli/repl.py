"""The interactive coding session: two lanes, a slash registry and real pauses.

The REPL is the only owner of lane state. Every message that is not a slash
command stays in the ask lane and is answered read-only; a coding run starts only
after ``/task`` and an explicit deterministic confirmation. There is no shell
escape: commands run inside a task's sandbox, and declared host tools run through
the host-tool policy with approval.

Configuration resolves an explicit --config file (authoritative and the only
config source) or the repository layer, then the user layer, then the versioned
built-in preset; model selection stays explicit and fails closed before task
execution. The resolution is printed at startup, the ask lane works without a
model, and a non-git launch directory is refused before a store, facade, worktree
or sandbox exists.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import inspect
import os
import re
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

from ..config.loader import (
    CodingConfigError,
    LoadedCodingConfig,
    load_coding_config,
)
from ..config.schema import CodingConfig
from ..facade import OrchidCodingAgent, exit_code_for
from ..run.session import Clock, CodingRunResult, SystemClock
from ..run.task import CodingTaskSpec
from ..store.base import CodingSession, OrchidCodingStore
from ..store.sqlite import OrchidSQLiteCodingStore
from ..symbols.query import search as search_symbols
from ..symbols.repo_map import RepoMap, RepoMapBuilder
from .approvals import InlineApprovals, Output
from .progress import DEFAULT_POLL_INTERVAL, iter_live_run_events, render_progress_event
from .render import (
    ColorMode,
    render_diff,
    render_error,
    render_heading,
    render_metadata,
    render_prompt,
    render_status,
    render_success,
    render_warning,
)

__all__ = [
    "KNOWN_COMMANDS",
    "SLASH_HELP",
    "CodingRepl",
    "ReadlineCompletion",
    "RepositoryAskResponder",
    "SlashHelp",
    "complete_line",
    "configure_readline_completion",
    "make_readline_completer",
    "prompt_prefix",
    "slash_help_text",
    "suggest_command",
]

InputFunc = Callable[[str], str]
RepositoryResolver = Callable[[Path], Path | None]
ConfigLoader = Callable[..., LoadedCodingConfig]
StoreFactory = Callable[[CodingConfig], OrchidCodingStore]
FacadeFactory = Callable[[], Any]
EditorRunner = Callable[[tuple[str, ...], Path], int]
ApplierFactory = Callable[[Path], Any]

_TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "partial", "failed", "aborted", "cancelled"})
KNOWN_COMMANDS: tuple[str, ...] = (
    "/task",
    "/status",
    "/diff",
    "/approvals",
    "/quota",
    "/workspace",
    "/model",
    "/resume",
    "/quit",
    "/help",
)
_YES = frozenset({"y", "yes"})
_KEEP = frozenset({"k", "keep"})
_DISCARD = frozenset({"d", "discard"})
_INSTRUCTION = re.compile(
    r"^\s*(?:please\s+)?(?:run|fix|implement|add|change|update|refactor|test|make|create|remove|delete|write|build|install)\b",
    re.IGNORECASE,
)
_TOKEN = re.compile(r"[A-Za-z0-9_./\\-]+")
_ASK_FILE_LINES = 120
_ASK_SYMBOL_LIMIT = 12
_SHELL_ESCAPE_MESSAGE = (
    "shell escapes are not available in the coding REPL. Commands run only inside a task's "
    "sandbox against the allowlist, and declared host tools run through the host-tool policy "
    "with approval. Use /task <goal> for work that needs to execute anything."
)
_ROLE_NAMES: tuple[str, ...] = ("planner", "implementer", "verifier")
_COMPLETION_IGNORES: frozenset[str] = frozenset(
    {".git", ".venv", "__pycache__", "node_modules", "dist", "build", "vendor"}
)
_UNSET = object()


@dataclass(frozen=True)
class SlashHelp:
    """One slash command's contextual help and examples."""

    command: str
    summary: str
    usage: str
    examples: tuple[str, ...]


# ORCHID-MEM: 01a27fce-130e-7159-9d7e-c31cf613784f — Discoverable REPL slash help, validation suggestions and stdlib readline completion.
class SlashHelpRegistry:
    """Contextual slash-command help, validation suggestions and readline completion."""

    entries: Mapping[str, SlashHelp] = MappingProxyType(
        {
            "/task": SlashHelp(
                "/task",
                "Start a coding run from a non-empty goal (asks for confirmation).",
                "/task <goal>",
                ("/task Fix the parser", "/task Add pagination tests for src/api.py"),
            ),
            "/status": SlashHelp(
                "/status",
                "Show the lane, session, current run and pending approval status.",
                "/status",
                ("/status",),
            ),
            "/diff": SlashHelp(
                "/diff",
                "Show the accumulated diff for the current run.",
                "/diff",
                ("/diff",),
            ),
            "/approvals": SlashHelp(
                "/approvals",
                "Render the pending approval and decide with a/r/e/q.",
                "/approvals",
                ("/approvals",),
            ),
            "/quota": SlashHelp(
                "/quota",
                "Show configured quota windows, models and exhaustion policy.",
                "/quota",
                ("/quota",),
            ),
            "/workspace": SlashHelp(
                "/workspace",
                "Show launch directory, repository, config, store and current run.",
                "/workspace",
                ("/workspace",),
            ),
            "/model": SlashHelp(
                "/model",
                "Show resolved models for all roles or one role.",
                "/model [planner|implementer|verifier]",
                ("/model", "/model implementer"),
            ),
            "/resume": SlashHelp(
                "/resume",
                "Resume the current or named paused/running run.",
                "/resume [run-id]",
                ("/resume", "/resume run-1"),
            ),
            "/quit": SlashHelp(
                "/quit",
                "Ask to keep or discard the session and leave the REPL.",
                "/quit",
                ("/quit",),
            ),
            "/help": SlashHelp(
                "/help",
                "Show slash-command help or contextual help for one command.",
                "/help [command]",
                ("/help", "/help /task"),
            ),
        }
    )


SLASH_HELP: Mapping[str, SlashHelp] = SlashHelpRegistry.entries


def _normalize_command(command: str) -> str:
    value = command.strip().lower()
    return value if value.startswith("/") else f"/{value}"


def suggest_command(command: str) -> str | None:
    """Return one unambiguous closest slash command, or ``None``."""

    candidate = _normalize_command(command)
    matches = difflib.get_close_matches(candidate, KNOWN_COMMANDS, n=3, cutoff=0.55)
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    best = difflib.SequenceMatcher(None, candidate, matches[0]).ratio()
    second = difflib.SequenceMatcher(None, candidate, matches[1]).ratio()
    return matches[0] if best - second >= 0.15 else None


def _unknown_command_text(command: str) -> str:
    normalized = command.strip()
    shown = normalized if normalized.startswith("/") else f"/{normalized}"
    detail = f"{shown}. Known commands: {', '.join(KNOWN_COMMANDS)}"
    suggestion = suggest_command(shown)
    if suggestion:
        detail += f". Did you mean {suggestion}?"
    return detail


def _invalid_argument_text(name: str, argument: str) -> str | None:
    """Return a validation message for a slash command, or ``None`` when valid."""

    argument = argument.strip()
    if argument:
        entry = SLASH_HELP.get(name)
        usage = entry.usage if entry is not None else name
        return f"{name} takes no arguments; usage: {usage}"
    return None


def slash_help_text(command: str | None = None, *, mode: ColorMode = "plain") -> str:
    """Render all slash-command help or contextual help for one command."""

    if command is not None and command.strip():
        requested = command.strip()
        normalized = _normalize_command(requested)
        entry = SLASH_HELP.get(normalized)
        if entry is None:
            return render_error("unknown command", _unknown_command_text(requested), mode=mode)
        lines = [
            render_heading(f"{entry.command} — {entry.summary}", mode=mode),
            render_metadata(f"usage: {entry.usage}", mode=mode),
            render_metadata("examples:", mode=mode),
        ]
        lines.extend(render_metadata(f"  {example}", mode=mode) for example in entry.examples)
        return "\n".join(lines)
    lines = [render_heading("slash commands:", mode=mode)]
    for name in KNOWN_COMMANDS:
        entry = SLASH_HELP[name]
        lines.append(render_heading(f"{entry.command} — {entry.summary}", mode=mode))
        lines.append(render_metadata(f"  usage: {entry.usage}", mode=mode))
        lines.append(render_metadata(f"  examples: {'; '.join(entry.examples)}", mode=mode))
    return "\n".join(lines)


def prompt_prefix(lane: str, *, active_run_id: str | None = None) -> str:
    """Return a consistent REPL prompt prefix with lane and active run when relevant."""

    if active_run_id:
        return f"[{lane} {active_run_id}] "
    return f"[{lane}] "


def _file_completion_token(text: str, workspace: Path) -> list[str]:
    if not text:
        return []
    if text.endswith(" "):
        return []
    head, token = text.rsplit(" ", 1) if " " in text else ("", text)
    if not token or token.startswith(("/", "~")) or ".." in token.split("/"):
        return []
    root = Path(workspace).expanduser().resolve()
    if not root.is_dir():
        return []
    matches: list[str] = []
    try:
        for directory, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(name for name in dirnames if name not in _COMPLETION_IGNORES)
            relative_dir = Path(directory).relative_to(root)
            for dirname in dirnames:
                relative = (relative_dir / dirname).as_posix()
                if relative.startswith(token):
                    matches.append(relative + "/")
            for filename in sorted(filenames):
                relative = (relative_dir / filename).as_posix()
                if relative.startswith(token):
                    matches.append(relative)
            if len(matches) >= 200:
                break
    except OSError:
        return []
    matches = sorted(dict.fromkeys(matches))[:200]
    prefix = f"{head} " if head else ""
    return [f"{prefix}{match}" for match in matches]


def _resolve_run_ids(run_ids: Sequence[str] | Callable[[], Sequence[str]]) -> Sequence[str]:
    if callable(run_ids):
        try:
            values = run_ids()
        except Exception:  # noqa: BLE001 - a broken completion source must not break input
            return ()
        return tuple(str(value) for value in values if value)
    return tuple(str(value) for value in run_ids if value)


def complete_line(
    text: str,
    *,
    workspace: Path,
    known_commands: Sequence[str] = KNOWN_COMMANDS,
    roles: Sequence[str] = _ROLE_NAMES,
    run_ids: Sequence[str] | Callable[[], Sequence[str]] = (),
) -> list[str]:
    """Return deterministic readline completions for the current line."""

    if not text:
        return []
    if not text.startswith("/"):
        return _file_completion_token(text, workspace)
    if " " not in text:
        return [command for command in known_commands if command.startswith(text.lower())]
    command, _, argument = text.partition(" ")
    name = command.lower()
    if name == "/help":
        if " " in argument.strip():
            return []
        fragment = argument.strip().lower()
        matches = []
        for candidate in known_commands:
            bare = candidate.lstrip("/")
            if candidate.lower().startswith(fragment) or (fragment and bare.lower().startswith(fragment)):
                matches.append(f"{command} {candidate}")
        return matches
    if name == "/model":
        if " " in argument.strip():
            return []
        fragment = argument.strip().lower()
        return [f"{command} {role}" for role in roles if role.startswith(fragment)]
    if name == "/resume":
        if " " in argument.strip():
            return []
        fragment = argument.strip()
        return [f"{command} {run_id}" for run_id in _resolve_run_ids(run_ids) if run_id.startswith(fragment)]
    if name == "/task":
        return _file_completion_token(text, workspace)
    return []


def make_readline_completer(
    *,
    workspace: Path,
    known_commands: Sequence[str] = KNOWN_COMMANDS,
    run_ids: Sequence[str] | Callable[[], Sequence[str]] = (),
) -> Callable[[str, int], str | None]:
    """Build a readline ``(text, state)`` completer over :func:`complete_line`."""

    cached_text: str | None = None
    cached_matches: list[str] = []

    def completer(text: str, state: int) -> str | None:
        nonlocal cached_text, cached_matches
        if state == 0 or text != cached_text:
            cached_text = text
            cached_matches = complete_line(
                text,
                workspace=workspace,
                known_commands=known_commands,
                run_ids=run_ids,
            )
        if 0 <= state < len(cached_matches):
            return cached_matches[state]
        return None

    return completer


class ReadlineCompletion:
    """Handle that restores the previous readline completer and delimiters."""

    def __init__(self, module: Any, previous_completer: Any, previous_delims: Any) -> None:
        self._module = module
        self._previous_completer = previous_completer
        self._previous_delims = previous_delims
        self._active = True

    @property
    def active(self) -> bool:
        return self._active

    def restore(self) -> None:
        if not self._active:
            return
        self._active = False
        try:
            setter = getattr(self._module, "set_completer", None)
            if callable(setter):
                setter(self._previous_completer)
        except Exception:  # noqa: BLE001, S110 - restoring a TTY helper must stay best effort
            pass
        try:
            setter = getattr(self._module, "set_completer_delims", None)
            if callable(setter) and self._previous_delims is not None:
                setter(self._previous_delims)
        except Exception:  # noqa: BLE001, S110 - restoring a TTY helper must stay best effort
            pass


def configure_readline_completion(
    readline_module: Any = _UNSET,
    *,
    stream: Any = _UNSET,
    stdin: Any = _UNSET,
    workspace: Path | None = None,
    known_commands: Sequence[str] = KNOWN_COMMANDS,
    run_ids: Sequence[str] | Callable[[], Sequence[str]] = (),
) -> ReadlineCompletion | None:
    """Configure stdlib readline completion only for an available TTY stream."""

    if readline_module is _UNSET:
        try:
            import readline as readline_module  # type: ignore[no-redef]
        except ImportError:
            return None
    if readline_module is None or readline_module is False:
        return None
    chosen_stream = stream if stream is not _UNSET else (stdin if stdin is not _UNSET else sys.stdin)
    try:
        isatty = getattr(chosen_stream, "isatty", None)
        if not callable(isatty) or not bool(isatty()):
            return None
    except Exception:  # noqa: BLE001 - a broken stream disables completion deterministically
        return None
    setter = getattr(readline_module, "set_completer", None)
    if not callable(setter):
        return None
    getter = getattr(readline_module, "get_completer", None)
    try:
        previous_completer = getter() if callable(getter) else None
    except Exception:  # noqa: BLE001 - preserve a missing previous completer as None
        previous_completer = None
    delims_getter = getattr(readline_module, "get_completer_delims", None)
    try:
        previous_delims = delims_getter() if callable(delims_getter) else None
    except Exception:  # noqa: BLE001 - preserve a missing previous delimiter state as None
        previous_delims = None
    completer = make_readline_completer(
        workspace=workspace or Path.cwd(),
        known_commands=known_commands,
        run_ids=run_ids,
    )
    delims_setter = getattr(readline_module, "set_completer_delims", None)
    try:
        setter(completer)
        # Keep spaces inside the completion word so Python's readline passes the
        # whole line to complete_line instead of only the last word.
        if callable(delims_setter):
            delims_setter("\t\n")
        binder = getattr(readline_module, "parse_and_bind", None)
        if callable(binder):
            binder("tab: complete")
    except Exception:  # noqa: BLE001 - completion is best effort and must never break input
        try:
            setter(previous_completer)
        except Exception:  # noqa: BLE001, S110 - ignore failed rollback
            pass
        try:
            if callable(delims_setter) and previous_delims is not None:
                delims_setter(previous_delims)
        except Exception:  # noqa: BLE001, S110 - ignore failed rollback
            pass
        return None
    return ReadlineCompletion(readline_module, previous_completer, previous_delims)


class AskResponder(Protocol):
    """Answer one ask-lane question without a run, a worktree or a write."""

    async def answer(self, question: str) -> str: ...


class RepositoryAskResponder:
    """Deterministic, read-only answers from the repo map and file reads.

    No model is called: the ask lane is deliberately the cheapest, safest lane,
    and a lexical symbol lookup is enough to point the operator at the code.
    """

    def __init__(
        self,
        repository: Path,
        *,
        include: Sequence[str] | None = None,
        exclude: Sequence[str] | None = None,
    ) -> None:
        self._repository = Path(repository).expanduser().resolve()
        self._include = tuple(include) if include is not None else None
        self._exclude = tuple(exclude) if exclude is not None else None
        self._map: RepoMap | None = None

    async def answer(self, question: str) -> str:
        try:
            repo_map = await self._repo_map()
        except (OSError, ValueError) as exc:
            return f"cannot read the repository: {exc}"
        lines = ["read-only repository answer (ask lane)"]
        symbols = _matching_symbols(repo_map, question)
        if symbols:
            lines.append("symbols:")
            for symbol in symbols:
                lines.append(f"- {symbol.path}:{symbol.lineno} {symbol.qualname} — {symbol.signature}")
        files = _named_files(self._repository, question)
        for relative, path in files:
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            lines.append(f"--- {relative} (first {_ASK_FILE_LINES} lines) ---")
            for number, source in enumerate(text.splitlines()[:_ASK_FILE_LINES], start=1):
                lines.append(f"{number:>4}: {source}")
        if len(lines) == 1:
            lines.append(
                "No matching symbols or files. Name a repository-relative path or a symbol, "
                "and use /task <goal> when you want a change instead of an answer."
            )
        return "\n".join(lines)

    async def _repo_map(self) -> RepoMap:
        if self._map is None:
            arguments: dict[str, Any] = {}
            if self._include is not None:
                arguments["include"] = self._include
            if self._exclude is not None:
                arguments["exclude"] = self._exclude
            builder = RepoMapBuilder(self._repository, **arguments)
            self._map = await builder.build(cache=None)
        return self._map


_UNCHANGED = object()
_RESUME_STARTED = object()


class _ResumeProxy:
    """Forward approval decisions while starting the resumed run in the background."""

    def __init__(self, repl: CodingRepl, facade: Any) -> None:
        self._repl = repl
        self._facade = facade

    def __getattr__(self, name: str) -> Any:
        return getattr(self._facade, name)

    async def resume(self, run_id: str, decision: Any) -> Any:
        return await self._repl._start_resume_task(run_id, decision)


# ORCHID-MEM: 01a26996-01af-7d36-90b6-59009d7b6399 — Interactive REPL: ask/task lanes, launch-directory config, approvals and quit.
class CodingRepl:
    """One interactive session on one launch directory."""

    def __init__(
        self,
        workspace: str | Path,
        *,
        home: str | Path | None = None,
        config_path: str | Path | None = None,
        config_loader: ConfigLoader | None = None,
        repository_resolver: RepositoryResolver | None = None,
        facade: Any | None = None,
        facade_factory: FacadeFactory | None = None,
        store: OrchidCodingStore | None = None,
        store_factory: StoreFactory | None = None,
        ask_responder: AskResponder | None = None,
        approvals: InlineApprovals | None = None,
        editor_runner: EditorRunner | None = None,
        applier_factory: ApplierFactory | None = None,
        input_func: InputFunc = input,
        output: Output = print,
        clock: Clock | None = None,
        color_mode: ColorMode = "plain",
        readline_module: Any = _UNSET,
        stdin: Any | None = None,
        progress_poll_interval: float = DEFAULT_POLL_INTERVAL,
        progress_sleep: Callable[[float], Any] | None = None,
    ) -> None:
        self.workspace = Path(workspace).expanduser()
        self._home = Path(home).expanduser() if home is not None else None
        self._config_path = Path(config_path).expanduser() if config_path is not None else None
        self._config_loader = config_loader or load_coding_config
        self._repository_resolver = repository_resolver or _git_toplevel
        self._initial_facade = facade
        self._facade_factory = facade_factory
        self._initial_store = store
        self._store_factory = store_factory
        self._ask = ask_responder
        self._approvals = approvals
        self._editor_runner = editor_runner
        self._applier_factory = applier_factory
        self._input = input_func
        self._output = output
        self._clock = clock or SystemClock()
        self._color_mode = color_mode
        self._readline_module = readline_module
        self._stdin = stdin
        self._readline_session: ReadlineCompletion | None = None

        self.repository = self._repository_resolver(self.workspace)
        self.loaded: LoadedCodingConfig | None = None
        self.config: CodingConfig | None = None
        self.using_defaults = False
        self._store: OrchidCodingStore | None = None
        self._store_opened = False
        self._facade: Any | None = None
        self._facade_context: Any | None = None
        self._session: CodingSession | None = None
        self._lane = "ask"
        self._current_run_id: str | None = None
        self._active_run_id: str | None = None
        self._running = False
        self._quit_requested = False
        self._run_task: asyncio.Task[Any] | None = None
        self._task_run_id: str | None = None
        self._pending_input: asyncio.Task[str] | None = None
        self._buffered_inputs: list[str] = []
        self._resuming_run_id: str | None = None
        self._progress_poll_interval = progress_poll_interval
        self._progress_sleep = progress_sleep
        self._progress_task: asyncio.Task[Any] | None = None
        self._progress_run_id: str | None = None
        self._progress_cursors: dict[str, int] = {}
        self._progress_buffer: list[str] = []

    # ── Lifecycle ─────────────────────────────────────────────────────────

    def run(self) -> int:
        """Run the blocking session; a fresh loop keeps aiosqlite on one loop."""

        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(self._run())
        except Exception as exc:  # noqa: BLE001 - the CLI boundary maps every failure to a status
            code = getattr(exc, "code", None)
            if not isinstance(code, str) or not code:
                code = "internal_error"
            self._output(render_error(code, str(exc), mode=self._color_mode))
            return exit_code_for(code)
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    async def _run(self) -> int:
        if self.repository is None:
            self._output(render_warning(_not_git_message(self.workspace), mode=self._color_mode, prefix=""))
            return 2
        try:
            self._load_configuration()
        except CodingConfigError as exc:
            self._output(render_error("config_invalid", str(exc), mode=self._color_mode))
            return 2
        self._print_resolution()
        try:
            await self._open_store()
            await self._open_facade()
            await self._create_session()
            self._output(
                render_metadata(
                    f"session {self._session.id} open on {self.repository}; lane: {self._lane}; store: {self._store_path()}",
                    mode=self._color_mode,
                )
            )
            self._configure_readline()
            try:
                await self._loop()
            finally:
                self._restore_readline()
        finally:
            await self._shutdown()
        return 0

    async def _shutdown(self) -> None:
        await self._stop_progress()
        try:
            self._flush_progress_buffer()
        except Exception:  # noqa: BLE001 - shutdown must not hide the session outcome
            self._progress_buffer.clear()
        self._progress_buffer.clear()
        if self._run_task is not None:
            task, self._run_task = self._run_task, None
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._pending_input is not None:
            pending, self._pending_input = self._pending_input, None
            pending.cancel()
        if self._facade_context is not None:
            try:
                await self._facade_context.__aexit__(None, None, None)
            except Exception as exc:  # noqa: BLE001 - shutdown must not hide the session outcome
                self._output(render_warning(f"closing the coding facade failed: {exc}", mode=self._color_mode))
            self._facade_context = None
            self._facade = None
        if self._store is not None and self._store_opened:
            try:
                await self._store.close()
            except Exception as exc:  # noqa: BLE001 - shutdown must not hide the session outcome
                self._output(render_warning(f"closing the coding store failed: {exc}", mode=self._color_mode))
            self._store_opened = False

    # ── Configuration ─────────────────────────────────────────────────────

    def _load_configuration(self) -> None:
        loaded = self._config_loader(self._config_path, repository=self.repository, home=self._home)
        self.loaded = loaded
        self.config = loaded.config
        self.using_defaults = loaded.source_path is None
        self._lane = loaded.config.interactive.default_mode
        if self._ask is None and self.repository is not None:
            self._ask = RepositoryAskResponder(
                self.repository,
                include=loaded.config.target.include,
                exclude=loaded.config.target.exclude,
            )

    def _print_resolution(self) -> None:
        loaded = self.loaded
        assert loaded is not None
        if not loaded.config.interactive.show_resolution:
            return
        self._output(render_metadata(loaded.render_resolution(), mode=self._color_mode))
        interactive = loaded.config.interactive
        self._output(
            render_metadata(
                "  interactive:"
                f" default_mode={interactive.default_mode}"
                f" confirm_task_start={interactive.confirm_task_start}"
                f" editor={interactive.editor}",
                mode=self._color_mode,
            )
        )
        if self.using_defaults:
            self._output(
                render_metadata(
                    "  note: built-in role templates loaded from the versioned preset",
                    mode=self._color_mode,
                )
            )
        if loaded.missing_models:
            self._output(
                render_warning(
                    "  model: missing for "
                    + ", ".join(loaded.missing_models)
                    + "; set agents.<role>.llm.model or ORCHID_CODING_MODEL before starting a task "
                    "(the ask lane remains available)",
                    mode=self._color_mode,
                    prefix="",
                )
            )

    # ── Store, facade and session ─────────────────────────────────────────

    async def _open_store(self) -> None:
        if self._initial_store is not None:
            self._store = self._initial_store
        elif self._store_factory is not None:
            assert self.config is not None
            self._store = self._store_factory(self.config)
        else:
            assert self.config is not None
            self._store = OrchidSQLiteCodingStore(self.config.store.path)
        await self._store.open()
        self._store_opened = True

    async def _open_facade(self) -> None:
        try:
            candidate: Any | None = self._initial_facade
            if candidate is None and self._facade_factory is not None:
                candidate = self._facade_factory()
            elif candidate is None and self.config is not None and self.config.enabled:
                candidate = OrchidCodingAgent.from_config_path(
                    self._config_path,
                    repository=self.repository,
                    home=self._home,
                )
            if candidate is None:
                return
            enter = getattr(candidate, "__aenter__", None)
            if enter is None:
                self._facade = candidate
                return
            self._facade = await enter()
            self._facade_context = candidate
        except Exception as exc:  # noqa: BLE001 - a broken task lane must not disable ask
            code = getattr(exc, "code", None) or "internal_error"
            self._output(render_warning(f"task lane unavailable ({code}): {exc}", mode=self._color_mode, prefix=""))
            self._facade = None

    async def _create_session(self) -> None:
        assert self._store is not None
        assert self.repository is not None
        now = self._now()
        session = CodingSession(
            id=uuid.uuid4().hex,
            workspace=str(self.repository),
            lane=self._lane,
            created_at=now,
            updated_at=now,
        )
        self._session = await self._store.create_session(session)

    async def _update_session(
        self,
        *,
        lane: str | None = None,
        current_run_id: str | None | object = _UNCHANGED,
        branch: str | None | object = _UNCHANGED,
    ) -> None:
        if self._session is None or self._store is None:
            return
        changes: dict[str, Any] = {"updated_at": self._now()}
        if lane is not None:
            changes["lane"] = lane
        if current_run_id is not _UNCHANGED:
            changes["current_run_id"] = current_run_id
        if branch is not _UNCHANGED:
            changes["branch"] = branch
        self._session = replace(self._session, **changes)
        try:
            await self._store.update_session(self._session)
        except Exception as exc:  # noqa: BLE001 - session persistence must not kill an answer
            self._output(render_warning(f"could not persist the session: {exc}", mode=self._color_mode))

    async def _switch_lane(self, lane: str) -> None:
        self._lane = lane
        await self._update_session(lane=lane)

    def _store_path(self) -> str:
        path = getattr(self._store, "path", None)
        return str(path) if path is not None else type(self._store).__name__

    # ── Main loop ─────────────────────────────────────────────────────────

    async def _loop(self) -> None:
        while True:
            if self._run_task is not None:
                if await self._pump_active_run():
                    return
                continue
            try:
                raw = await self._read_line(self._prompt_text(self._prompt_prefix()))
            except EOFError:
                self._output(render_metadata("end of input; asking about the session", mode=self._color_mode))
                await self._quit()
                return
            except KeyboardInterrupt:
                self._output("")
                await self._quit()
                return
            text = raw.strip()
            if not text:
                continue
            if await self._handle_line(text):
                return

    async def _read_line(self, prompt: str) -> str:
        if self._buffered_inputs:
            return self._buffered_inputs.pop(0)
        if self._pending_input is not None:
            task, self._pending_input = self._pending_input, None
            try:
                return await task
            finally:
                self._flush_progress_buffer()
        return await asyncio.to_thread(self._input, prompt)

    def _prompt_text(self, prompt: str) -> str:
        return render_prompt(prompt, mode=self._color_mode)

    def _prompt_prefix(self) -> str:
        return prompt_prefix(self._lane, active_run_id=self._active_run_id)

    def _configure_readline(self) -> None:
        if self._input is not input or self._readline_session is not None or self._readline_module is None:
            return
        self._readline_session = configure_readline_completion(
            self._readline_module,
            stream=self._stdin if self._stdin is not None else _UNSET,
            workspace=self.repository or self.workspace,
            known_commands=KNOWN_COMMANDS,
            run_ids=lambda: (self._current_run_id,) if self._current_run_id else (),
        )

    def _restore_readline(self) -> None:
        session, self._readline_session = self._readline_session, None
        if session is not None:
            session.restore()

    async def _pump_active_run(self) -> bool:
        """Keep reading input while the background coding run is active."""

        task = self._run_task
        assert task is not None
        await asyncio.sleep(0)
        if task.done():
            await self._finish_run_task(task)
            return self._quit_requested
        if self._pending_input is None:
            self._pending_input = asyncio.create_task(
                asyncio.to_thread(self._input, self._prompt_text(self._prompt_prefix()))
            )
        reader = self._pending_input
        progress = self._progress_task if self._progress_task is not None and not self._progress_task.done() else None
        wait_set: set[asyncio.Task[Any]] = {reader, task}
        if progress is not None:
            wait_set.add(progress)
        done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            if reader.done() and not reader.cancelled():
                self._pending_input = None
                try:
                    self._buffered_inputs.append(reader.result())
                except (EOFError, KeyboardInterrupt):
                    pass
                except Exception:  # noqa: BLE001, S110 - a failed reader must not hide the run result
                    pass
            if self._pending_input is None:
                self._flush_progress_buffer()
            await self._finish_run_task(task)
            return self._quit_requested
        if progress is not None and progress in done:
            self._progress_task = None
            if reader not in done:
                return False
        self._pending_input = None
        self._flush_progress_buffer()
        try:
            raw = reader.result()
        except EOFError:
            self._output(render_metadata("end of input; asking about the session", mode=self._color_mode))
            await self._quit()
            return True
        except KeyboardInterrupt:
            self._output("")
            await self._quit()
            return True
        text = raw.strip()
        if not text:
            return False
        return await self._handle_line(text)

    def _start_progress(self, run_id: str, *, after: int = 0) -> None:
        if self._facade is None:
            return
        watch = getattr(self._facade, "watch_events", None)
        poll = getattr(self._facade, "run_events", None)
        if not callable(watch) and not callable(poll):
            return
        self._progress_run_id = run_id
        self._progress_task = asyncio.create_task(self._progress_reader(run_id, after))

    def _render_progress_line(self, envelope: Any) -> str | None:
        try:
            return render_progress_event(envelope, mode=self._color_mode)
        except Exception:  # noqa: BLE001 - rendering must never change the run or session
            return None

    def _emit_progress_line(self, line: str) -> None:
        if self._pending_input is not None and not self._pending_input.done():
            if len(self._progress_buffer) >= 200:
                self._progress_buffer = self._progress_buffer[-199:]
            self._progress_buffer.append(line)
            return
        self._output(line)

    def _flush_progress_buffer(self) -> None:
        if not self._progress_buffer:
            return
        lines, self._progress_buffer = self._progress_buffer, []
        for line in lines:
            self._output(line)

    async def _progress_reader(self, run_id: str, after: int) -> None:
        try:
            async for envelope in iter_live_run_events(
                self._facade,
                run_id,
                after=after,
                poll_interval=self._progress_poll_interval,
                sleep=self._progress_sleep,
                keep_going=lambda: (
                    self._task_run_id == run_id
                    and self._active_run_id == run_id
                    and self._run_task is not None
                    and not self._run_task.done()
                ),
            ):
                seq = envelope.get("seq") if isinstance(envelope, Mapping) else getattr(envelope, "seq", None)
                if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 0:
                    self._progress_cursors[run_id] = max(self._progress_cursors.get(run_id, 0), seq)
                line = self._render_progress_line(envelope)
                if line is not None:
                    self._emit_progress_line(line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - progress must never alter the run or session
            code = getattr(exc, "code", None) or type(exc).__name__
            self._emit_progress_line(
                render_warning(f"progress unavailable ({code}); the run continues", mode=self._color_mode, prefix="")
            )

    async def _stop_progress(self) -> None:
        task, self._progress_task = self._progress_task, None
        if task is None:
            return
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def _drain_progress(self, run_id: str) -> None:
        if self._facade is None:
            return
        method = getattr(self._facade, "run_events", None)
        if not callable(method):
            return
        cursor = self._progress_cursors.get(run_id, 0)

        def emit(envelope: Any) -> None:
            nonlocal cursor
            try:
                seq = envelope.get("seq") if isinstance(envelope, Mapping) else getattr(envelope, "seq", None)
                if isinstance(seq, bool) or not isinstance(seq, int) or seq <= cursor:
                    return
                cursor = seq
                self._progress_cursors[run_id] = max(self._progress_cursors.get(run_id, 0), seq)
            except Exception:  # noqa: BLE001 - rendering must never change the session outcome
                return
            line = self._render_progress_line(envelope)
            if line is not None:
                self._emit_progress_line(line)

        try:
            result = method(run_id, after=cursor)
            if inspect.isawaitable(result):
                result = await result
            if hasattr(result, "__aiter__"):
                async for envelope in result:
                    emit(envelope)
            elif result is not None:
                for envelope in result:
                    emit(envelope)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - best-effort final drain
            return
        if self._pending_input is None:
            self._flush_progress_buffer()

    async def _handle_line(self, text: str) -> bool:
        if text.startswith("!"):
            self._output(render_warning(_SHELL_ESCAPE_MESSAGE, mode=self._color_mode, prefix=""))
            return False
        if text.startswith("/"):
            await self._slash(text)
            return self._quit_requested
        if self._active_run_id is not None:
            await self._deliver_feedback(text)
            return False
        await self._ask_lane(text)
        return False

    async def _ask_lane(self, text: str) -> None:
        if self._ask is None:
            self._output(render_warning("the ask lane is unavailable", mode=self._color_mode, prefix=""))
            return
        try:
            answer = await self._ask.answer(text)
        except Exception as exc:  # noqa: BLE001 - an ask failure must not become a run
            self._output(render_error("ask failed", str(exc), mode=self._color_mode))
            return
        self._output(answer)
        if _INSTRUCTION.search(text):
            self._output(
                render_warning(
                    "ask lane only: no coding run was started. Use /task <goal> when you want a run "
                    "with a worktree, sandbox, diff approval and a kept branch.",
                    mode=self._color_mode,
                    prefix="",
                )
            )

    async def _deliver_feedback(self, text: str) -> None:
        if self._active_run_id is None:
            return
        send = getattr(self._facade, "send_feedback", None) if self._facade is not None else None
        if not callable(send):
            self._output(
                render_warning(
                    "live feedback is not supported by this facade; this message was not sent and no "
                    "second run was started. Wait for the run to pause, then reject with feedback from "
                    "/approvals.",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        try:
            await send(self._active_run_id, text)
        except Exception as exc:  # noqa: BLE001 - feedback is best effort, never a second run
            self._output(render_error("feedback was not delivered", str(exc), mode=self._color_mode))
            return
        self._output(render_success(f"feedback sent to run {self._active_run_id}", mode=self._color_mode))

    # ── Slash registry ────────────────────────────────────────────────────

    async def _slash(self, text: str) -> None:
        command, _, argument = text.partition(" ")
        name = command.lower()
        raw_argument = argument.strip()
        if name == "/help":
            parts = raw_argument.split()
            if len(parts) > 1:
                self._output(
                    render_error(
                        "invalid_argument",
                        "/help accepts at most one command; usage: /help [command]",
                        mode=self._color_mode,
                    )
                )
                return
            self._cmd_help(parts[0] if parts else None)
            return
        if name in {"/status", "/diff", "/approvals", "/quota", "/workspace", "/quit"}:
            message = _invalid_argument_text(name, raw_argument)
            if message:
                self._output(render_error("invalid_argument", message, mode=self._color_mode))
                return
        if name == "/task":
            await self._cmd_task(raw_argument)
        elif name == "/status":
            await self._cmd_status()
        elif name == "/diff":
            await self._cmd_diff()
        elif name == "/approvals":
            await self._cmd_approvals()
        elif name == "/quota":
            self._cmd_quota()
        elif name == "/workspace":
            self._cmd_workspace()
        elif name == "/model":
            self._cmd_model(raw_argument)
        elif name == "/resume":
            await self._cmd_resume(raw_argument)
        elif name == "/quit":
            await self._quit()
        else:
            self._output(
                render_error(
                    "unknown command",
                    _unknown_command_text(command),
                    mode=self._color_mode,
                )
            )

    def _cmd_help(self, command: str | None = None) -> None:
        if command is None:
            self._output(slash_help_text(mode=self._color_mode))
            return
        normalized = _normalize_command(command)
        if normalized not in SLASH_HELP:
            self._output(
                render_error(
                    "unknown command",
                    _unknown_command_text(command),
                    mode=self._color_mode,
                )
            )
            return
        self._output(slash_help_text(normalized, mode=self._color_mode))

    async def _cmd_task(self, goal: str) -> None:
        if not goal:
            self._output(
                render_error(
                    "invalid_argument",
                    "/task needs a non-empty goal; usage: /task <goal>",
                    mode=self._color_mode,
                )
            )
            return
        if self._running:
            self._output(
                render_warning(
                    "a coding run is already in progress; a second run was not started.",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        if self._active_run_id is not None:
            self._output(
                render_warning(
                    f"a run is already active (run {self._active_run_id}); type feedback or use "
                    "/approvals. A second run was not started.",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        if self._facade is None:
            if self.config is not None and not self.config.enabled:
                self._output(
                    render_warning(
                        "the task lane is disabled by configuration (coding.enabled is false)",
                        mode=self._color_mode,
                        prefix="",
                    )
                )
                return
            self._output(
                render_warning(
                    "the task lane is unavailable: no coding configuration with roles and agents was "
                    "loaded. The ask lane still works; create .orchid-coding.yaml or "
                    "~/.orchid/coding/agents.yaml to enable runs.",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        config = self.config
        assert config is not None
        self._output(render_metadata("task to start:", mode=self._color_mode))
        self._output(render_metadata(f"  goal: {goal}", mode=self._color_mode))
        self._output(
            render_metadata(
                "  acceptance: (none provided; the planner derives per-task acceptance commands)",
                mode=self._color_mode,
            )
        )
        self._output(render_metadata("  target paths: (repository scope from target.include)", mode=self._color_mode))
        self._output(render_metadata("  constraints: (none)", mode=self._color_mode))
        self._output(render_metadata(f"  diff cap: {config.limits.max_diff_lines} lines", mode=self._color_mode))
        if config.interactive.confirm_task_start:
            answer = self._read_answer("Start this coding run? [y/N]: ")
            if answer is None:
                await self._switch_lane("ask")
                self._output(
                    render_warning(
                        "no confirmation was read; the run was not started and the ask lane is unchanged",
                        mode=self._color_mode,
                        prefix="",
                    )
                )
                return
            if answer.strip().lower() not in _YES:
                await self._switch_lane("ask")
                self._output(
                    render_warning("run not started; staying in the ask lane", mode=self._color_mode, prefix="")
                )
                return
        else:
            self._output(
                render_metadata("confirmation disabled by configuration; starting the run", mode=self._color_mode)
            )
        await self._start_run(goal)

    async def _start_run(self, goal: str) -> None:
        assert self._facade is not None
        await self._switch_lane("task")
        await self._update_session(current_run_id=None)
        self._output(
            render_metadata(
                "starting the coding run; the ask lane is paused until it completes or pauses",
                mode=self._color_mode,
            )
        )
        self._output(
            render_metadata(
                "type feedback while the run is active to steer the current task; if the run pauses, "
                "reject it with feedback from /approvals",
                mode=self._color_mode,
            )
        )
        self._running = True
        spec = CodingTaskSpec(goal=goal)
        start = getattr(self._facade, "start_run_task", None)
        try:
            if callable(start):
                run_id, task = start(spec)
            else:
                run_id = None
                task = asyncio.create_task(self._facade.run(spec))
        except Exception as exc:  # noqa: BLE001 - a start failure returns to the ask lane
            self._running = False
            code = getattr(exc, "code", None) or "internal_error"
            self._output(render_warning(f"run failed ({code}): {exc}", mode=self._color_mode, prefix=""))
            await self._switch_lane("ask")
            return
        self._task_run_id = run_id
        self._run_task = task
        if run_id is not None:
            self._current_run_id = run_id
            self._active_run_id = run_id
            await self._update_session(current_run_id=run_id)
            self._start_progress(run_id, after=self._progress_cursors.get(run_id, 0))

    async def _finish_run_task(self, task: asyncio.Task[Any]) -> None:
        await self._stop_progress()
        run_id_hint = self._task_run_id or self._current_run_id
        self._run_task = None
        self._running = False
        self._task_run_id = None
        resuming_run_id = self._resuming_run_id
        self._resuming_run_id = None
        try:
            result = await task
        except asyncio.CancelledError:
            self._active_run_id = None
            self._flush_progress_buffer()
            raise
        except Exception as exc:  # noqa: BLE001 - a run failure returns to the ask lane
            if run_id_hint is not None:
                await self._drain_progress(run_id_hint)
            self._flush_progress_buffer()
            code = getattr(exc, "code", None) or "internal_error"
            if resuming_run_id is not None:
                self._current_run_id = resuming_run_id
                self._active_run_id = resuming_run_id
                await self._switch_lane("task")
                self._output(
                    render_error(
                        f"resume failed ({code})",
                        f"{exc}; run {resuming_run_id} remains paused; nothing was discarded",
                        mode=self._color_mode,
                    )
                )
                self._output(render_metadata("use /approvals when you are ready to try again", mode=self._color_mode))
                return
            self._active_run_id = None
            self._output(render_warning(f"run failed ({code}): {exc}", mode=self._color_mode, prefix=""))
            await self._switch_lane("ask")
            return
        if result.run_id:
            await self._drain_progress(result.run_id)
        self._flush_progress_buffer()
        await self._apply_run_result(result)
        if result.status == "paused":
            await self._handle_pending(result.run_id)
        else:
            await self._switch_lane("ask")
            self._output(
                render_metadata(
                    "back in the ask lane; /status and /diff keep the last run available",
                    mode=self._color_mode,
                )
            )

    async def _apply_run_result(self, result: CodingRunResult, *, lane: str | None = None) -> None:
        self._current_run_id = result.run_id
        self._active_run_id = result.run_id if result.status == "paused" else None
        chosen = lane or ("task" if result.status == "paused" else "ask")
        await self._switch_lane(chosen)
        await self._update_session(current_run_id=result.run_id, branch=result.branch)
        self._print_result(result)
        await self._release_terminal_active(result)

    async def _release_terminal_active(self, result: CodingRunResult) -> None:
        if self._active_run_id is None or result.run_id != self._active_run_id:
            return
        if result.status not in _TERMINAL_STATUSES:
            return
        self._active_run_id = None
        await self._switch_lane("ask")
        self._output(
            render_metadata(f"run {result.run_id} is {result.status}; the task lane is free", mode=self._color_mode)
        )

    def _print_result(self, result: CodingRunResult) -> None:
        lines = [render_status(result.status, mode=self._color_mode, prefix=f"run {result.run_id}")]
        if result.branch:
            lines.append(render_metadata(f"  branch: {result.branch}", mode=self._color_mode))
        if result.head_sha:
            lines.append(render_metadata(f"  head: {result.head_sha}", mode=self._color_mode))
        if result.diff_stat:
            lines.append(render_metadata(f"  diff: {result.diff_stat}", mode=self._color_mode))
        if result.detail:
            lines.append(render_metadata(f"  detail: {result.detail}", mode=self._color_mode))
        if result.approval_id:
            lines.append(render_metadata(f"  approval: {result.approval_id}", mode=self._color_mode))
        self._output("\n".join(lines))

    async def _cmd_status(self) -> None:
        self._output(render_metadata(f"lane: {self._lane}", mode=self._color_mode))
        self._output(render_metadata(f"repository: {self.repository}", mode=self._color_mode))
        self._output(
            render_metadata(
                f"session: {self._session.id if self._session is not None else '(none)'}",
                mode=self._color_mode,
            )
        )
        self._output(render_metadata(f"current run: {self._current_run_id or '(none)'}", mode=self._color_mode))
        if self._current_run_id is None or self._facade is None:
            return
        try:
            result = await self._facade.status(self._current_run_id)
        except Exception as exc:  # noqa: BLE001 - /status is a read
            code = getattr(exc, "code", None) or "internal_error"
            self._output(render_warning(f"status failed ({code}): {exc}", mode=self._color_mode, prefix=""))
            return
        self._print_result(result)
        if result.status in {"running", "paused"} and self._facade is not None:
            try:
                pending = await self._facade.pending_approval(self._current_run_id)
            except Exception:  # noqa: BLE001 - status stays readable if the approval read fails
                pending = None
            if pending is not None:
                self._output(
                    render_warning(
                        f"pending approval: {pending.kind} — {pending.summary} (task {pending.task_id})",
                        mode=self._color_mode,
                        prefix="",
                    )
                )
        await self._release_terminal_active(result)
        if result.status == "paused":
            self._output(
                render_warning(
                    "the run is paused; /approvals renders the pending decision",
                    mode=self._color_mode,
                    prefix="",
                )
            )

    async def _cmd_diff(self) -> None:
        if self._current_run_id is None:
            self._output(
                render_warning("no current run; start one with /task <goal>", mode=self._color_mode, prefix="")
            )
            return
        if self._facade is None:
            self._output(
                render_warning(
                    "no coding facade is open, so no diff can be read",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        try:
            result = await self._facade.status(self._current_run_id)
        except Exception as exc:  # noqa: BLE001 - /diff is a read
            code = getattr(exc, "code", None) or "internal_error"
            self._output(render_warning(f"diff failed ({code}): {exc}", mode=self._color_mode, prefix=""))
            return
        if result.diff.strip():
            self._output(render_diff(result.diff.rstrip(), mode=self._color_mode))
        else:
            self._output(render_metadata("(no diff)", mode=self._color_mode))
        await self._release_terminal_active(result)

    async def _cmd_approvals(self) -> None:
        if self._current_run_id is None:
            self._output(
                render_warning("no current run; start one with /task <goal>", mode=self._color_mode, prefix="")
            )
            return
        if self._facade is None:
            self._output(
                render_warning(
                    "no coding facade is open, so there is no approval to render",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        await self._handle_pending(self._current_run_id)

    def _cmd_quota(self) -> None:
        config = self.config
        if config is None:
            self._output(render_metadata("quota: (no configuration loaded)", mode=self._color_mode))
            return
        windows = ", ".join(config.quota.windows)
        self._output(render_metadata(f"quota windows: {windows}", mode=self._color_mode))
        if not config.quota.models:
            self._output(render_metadata("quota models: (none; usage is not capped)", mode=self._color_mode))
            return
        for model, entry in sorted(config.quota.models.items()):
            limits = ", ".join(f"{window}={limit}" for window, limit in sorted(entry.limits.items()))
            self._output(render_metadata(f"  {model}: role={entry.role} {limits}", mode=self._color_mode))
        self._output(render_metadata(f"on exhausted: {config.quota.on_exhausted}", mode=self._color_mode))

    def _cmd_workspace(self) -> None:
        config = self.config
        self._output(render_metadata(f"launch directory: {self.workspace}", mode=self._color_mode))
        self._output(render_metadata(f"repository: {self.repository}", mode=self._color_mode))
        self._output(
            render_metadata(
                f"config: {self.loaded.source_path if self.loaded and self.loaded.source_path else '(built-in defaults)'}",
                mode=self._color_mode,
            )
        )
        self._output(render_metadata(f"store: {self._store_path()}", mode=self._color_mode))
        if config is not None:
            self._output(render_metadata(f"worktree root: {config.workspace.worktree_root}", mode=self._color_mode))
            self._output(render_metadata(f"base ref: {config.workspace.base_ref}", mode=self._color_mode))
        self._output(render_metadata(f"current run: {self._current_run_id or '(none)'}", mode=self._color_mode))

    def _cmd_model(self, role: str = "") -> None:
        requested = role.strip().lower()
        if requested and (any(ch.isspace() for ch in requested) or requested not in _ROLE_NAMES):
            self._output(
                render_error(
                    "invalid_argument",
                    f"unknown model role {role.strip()!r}; usage: /model [planner|implementer|verifier]",
                    mode=self._color_mode,
                )
            )
            return
        target_roles = (requested,) if requested else _ROLE_NAMES
        roles = getattr(self._facade, "roles", None)
        if roles is not None:
            for role_name in target_roles:
                resolved = roles.get(role_name)
                fallback = f" fallback={resolved.fallback_model}" if resolved.fallback_model else ""
                self._output(
                    render_metadata(
                        f"{role_name}: {resolved.agent} model={resolved.model}{fallback}",
                        mode=self._color_mode,
                    )
                )
            return
        config = self.config
        if config is None or config.roles is None:
            self._output(
                render_metadata(
                    "model: (no roles configured; the ask lane is deterministic and model-free)",
                    mode=self._color_mode,
                )
            )
            return
        for role_name in target_roles:
            self._output(
                render_metadata(
                    f"{role_name}: agent={getattr(config.roles, role_name).agent} model=(resolved when the facade opens)",
                    mode=self._color_mode,
                )
            )

    async def _cmd_resume(self, run_id: str) -> None:
        if run_id and any(ch.isspace() for ch in run_id):
            self._output(
                render_error(
                    "invalid_argument",
                    "/resume takes one run id; usage: /resume [run-id]",
                    mode=self._color_mode,
                )
            )
            return
        target = run_id or self._current_run_id
        if not target:
            self._output(
                render_error(
                    "invalid_argument",
                    "/resume needs a run id when no run is current; usage: /resume [run-id] (or /resume after a run has been started)",
                    mode=self._color_mode,
                )
            )
            return
        if self._facade is None:
            self._output(
                render_warning(
                    "the task lane is unavailable: no coding facade is open",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        if self._active_run_id is not None and self._active_run_id != target:
            self._output(
                render_warning(
                    f"run {self._active_run_id} is still active; finish or reject it first",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        try:
            pending = await self._facade.pending_approval(target)
        except Exception as exc:  # noqa: BLE001 - a read failure must not change the session
            code = getattr(exc, "code", None) or "internal_error"
            self._output(render_warning(f"resume failed ({code}): {exc}", mode=self._color_mode, prefix=""))
            return
        result = None
        if pending is None:
            try:
                result = await self._facade.status(target)
            except Exception as exc:  # noqa: BLE001 - a read failure must not change the session
                code = getattr(exc, "code", None) or "internal_error"
                self._output(render_warning(f"resume failed ({code}): {exc}", mode=self._color_mode, prefix=""))
                return
            terminal = {"completed", "partial", "failed", "aborted", "cancelled"}
            if result.status in terminal:
                await self._release_terminal_active(result)
                self._output(
                    render_metadata(
                        f"run {target} is {result.status}; there is nothing to resume",
                        mode=self._color_mode,
                    )
                )
                return
        self._current_run_id = target
        self._active_run_id = target
        await self._switch_lane("task")
        await self._update_session(current_run_id=target)
        if pending is not None:
            await self._handle_pending(target)
            return
        assert result is not None
        self._print_result(result)
        if result.status == "paused":
            self._output(
                render_warning(
                    "the run is paused but no pending approval was found; use /status",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        self._output(
            render_metadata(
                f"run {target} is {result.status}; type feedback or use /approvals.",
                mode=self._color_mode,
            )
        )

    async def _handle_pending(self, run_id: str) -> None:
        if self._facade is None:
            self._output(
                render_warning(
                    "no coding facade is open, so there is no pending approval",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        try:
            request = await self._facade.pending_approval(run_id)
        except Exception as exc:  # noqa: BLE001 - a read failure must not decide anything
            code = getattr(exc, "code", None) or "internal_error"
            self._output(render_warning(f"approval read failed ({code}): {exc}", mode=self._color_mode, prefix=""))
            return
        if request is None:
            self._output(
                render_warning(
                    "no pending approval was found for the run; use /status",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        approvals = self._approvals_or_default()
        workspace_path = await self._workspace_for_run(run_id)
        try:
            result = await approvals.handle(
                _ResumeProxy(self, self._facade),
                run_id,
                request,
                workspace_path=workspace_path,
            )
        except Exception as exc:  # noqa: BLE001 - an approval failure must leave the run resumable
            code = getattr(exc, "code", None) or "internal_error"
            self._output(
                render_warning(
                    f"approval handling failed ({code}): {exc}; run {run_id} remains paused",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        if result is _RESUME_STARTED:
            return
        if result is None:
            self._output(
                render_warning(
                    f"run {run_id} remains paused; nothing was discarded",
                    mode=self._color_mode,
                    prefix="",
                )
            )
            return
        if result.run_id:
            await self._drain_progress(result.run_id)
        self._flush_progress_buffer()
        await self._apply_run_result(result)
        if result.status == "paused":
            self._output(
                render_warning(
                    "the run paused again; use /approvals for the next decision",
                    mode=self._color_mode,
                    prefix="",
                )
            )

    async def _start_resume_task(self, run_id: str, decision: Any) -> Any:
        assert self._facade is not None
        await self._switch_lane("task")
        await self._update_session(current_run_id=run_id)

        async def resume() -> CodingRunResult:
            return await self._facade.resume(run_id, decision)

        task = asyncio.create_task(resume())
        self._run_task = task
        self._running = True
        self._task_run_id = run_id
        self._resuming_run_id = run_id
        self._current_run_id = run_id
        self._active_run_id = run_id
        self._output(render_metadata(f"resuming run {run_id}; type feedback while it is active", mode=self._color_mode))
        self._start_progress(run_id, after=self._progress_cursors.get(run_id, 0))
        return _RESUME_STARTED

    def _approvals_or_default(self) -> InlineApprovals:
        if self._approvals is not None:
            return self._approvals
        assert self._store is not None
        config = self.config
        assert config is not None
        self._approvals = InlineApprovals(
            self._store,
            editor=config.interactive.editor,
            target=config.target,
            editor_runner=self._editor_runner,
            applier_factory=self._applier_factory,
            output=self._output,
            prompt=self._input,
            clock=self._clock,
            color_mode=self._color_mode,
        )
        return self._approvals

    async def _workspace_for_run(self, run_id: str) -> Path | None:
        if self._store is None:
            return None
        get_run = getattr(self._store, "get_run", None)
        if not callable(get_run):
            return None
        try:
            run = await get_run(run_id)
        except Exception:  # noqa: BLE001 - the editor path is optional; the failure is reported by approvals
            return None
        if run is None or not getattr(run, "workspace_path", None):
            return None
        return Path(run.workspace_path)

    # ── Quit ──────────────────────────────────────────────────────────────

    async def _quit(self) -> None:
        self._quit_requested = True
        while True:
            answer = self._read_answer("Keep this coding session? [k]eep / [d]iscard: ")
            if answer is None:
                self._output(
                    render_warning(
                        "no keep/discard answer was read; the session was left open and was not discarded",
                        mode=self._color_mode,
                        prefix="",
                    )
                )
                return
            choice = answer.strip().lower()
            if choice in _KEEP:
                session = self._session.id if self._session is not None else "(none)"
                self._output(render_success(f"session {session} kept", mode=self._color_mode))
                return
            if choice in _DISCARD:
                session = self._session.id if self._session is not None else "(none)"
                await self._update_session(lane="discarded", current_run_id=None)
                self._output(
                    render_metadata(
                        f"session {session} discarded; runs and branches are kept",
                        mode=self._color_mode,
                    )
                )
                return
            self._output(
                render_warning(
                    "choose keep or discard explicitly; nothing was assumed",
                    mode=self._color_mode,
                    prefix="",
                )
            )

    def _read_answer(self, prompt: str) -> str | None:
        try:
            return self._input(self._prompt_text(prompt))
        except (EOFError, KeyboardInterrupt):
            return None

    # ── Utilities ─────────────────────────────────────────────────────────

    def _now(self) -> str:
        now = self._clock.now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        return now.astimezone(UTC).isoformat(timespec="microseconds")


def _not_git_message(workspace: Path) -> str:
    return (
        f"orchid coding needs a git repository in the launch directory: {workspace} is not a git working tree.\n"
        "Start the session inside a repository, or run 'git init' there first. No worktree or sandbox was created."
    )


def _git_toplevel(workspace: Path) -> Path | None:
    path = Path(workspace).expanduser()
    if not path.is_dir():
        return None
    environment = os.environ.copy()
    environment.update({"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})
    try:
        completed = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    output = completed.stdout.strip()
    if not output:
        return None
    root = Path(output).expanduser()
    return root.resolve() if root.is_dir() else None


def _matching_symbols(repo_map: RepoMap, question: str) -> tuple[Any, ...]:
    found: dict[tuple[str, str, int], Any] = {}
    for symbol in search_symbols(repo_map, question, limit=_ASK_SYMBOL_LIMIT):
        found[(symbol.path, symbol.qualname, symbol.lineno)] = symbol
    if not found:
        for token in _TOKEN.findall(question):
            if len(token) < 3:
                continue
            for symbol in search_symbols(repo_map, token, limit=_ASK_SYMBOL_LIMIT):
                found[(symbol.path, symbol.qualname, symbol.lineno)] = symbol
            if len(found) >= _ASK_SYMBOL_LIMIT:
                break
    return tuple(list(found.values())[:_ASK_SYMBOL_LIMIT])


def _named_files(repository: Path, question: str) -> tuple[tuple[str, Path], ...]:
    files: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for token in _TOKEN.findall(question):
        relative = token.replace("\\", "/").strip().strip("'\"")
        if not relative or relative in seen:
            continue
        if "/" not in relative and "." not in relative:
            continue
        candidate = Path(relative)
        if candidate.is_absolute() or any(part == ".." for part in candidate.parts):
            continue
        try:
            path = (repository / candidate).resolve()
            path.relative_to(repository)
        except (OSError, ValueError):
            continue
        if path.is_file():
            seen.add(relative)
            files.append((candidate.as_posix(), path))
        if len(files) >= 2:
            break
    return tuple(files)
