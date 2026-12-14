"""The interactive coding session: two lanes, a slash registry and real pauses.

The REPL is the only owner of lane state. Every message that is not a slash
command stays in the ask lane and is answered read-only; a coding run starts only
after ``/task`` and an explicit deterministic confirmation. There is no shell
escape: commands run inside a task's sandbox, and declared host tools run through
the host-tool policy with approval.

Configuration resolves repository first, then the user layer, then built-in
defaults. The resolution is printed at startup, and a non-git launch directory is
refused before a store, facade, worktree or sandbox exists.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC
from pathlib import Path
from typing import Any, Protocol

from orchid_ai.config.schema_agent import OrchidAgentConfig

from ..agents.roles import resolve_roles
from ..config.loader import (
    REPOSITORY_CONFIG_NAMES,
    USER_CONFIG_NAMES,
    CodingConfigError,
    ConfigLayer,
    LoadedCodingConfig,
    load_coding_config,
)
from ..config.schema import CodingConfig, RoleConfig, RolesConfig, StoreConfig, WorkspaceConfig
from ..facade import OrchidCodingAgent, exit_code_for
from ..run.session import Clock, CodingRunResult, SystemClock
from ..run.task import CodingTaskSpec
from ..store.base import CodingSession, OrchidCodingStore
from ..store.sqlite import OrchidSQLiteCodingStore
from ..symbols.query import search as search_symbols
from ..symbols.repo_map import RepoMap, RepoMapBuilder
from ..workspace.git import WorkspaceGit
from .approvals import InlineApprovals, Output

__all__ = ["CodingRepl", "RepositoryAskResponder"]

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

_BUILTIN_PROMPTS: Mapping[str, str] = {
    "planner": (
        "You are the coding planner. Decompose the operator's goal into the smallest ordered task "
        "list, and give every task an executable acceptance command."
    ),
    "implementer": (
        "You are the coding implementer. Emit the smallest set of symbol-anchored edits that "
        "completes the current task."
    ),
    "verifier": (
        "You are the coding verifier. Check the current task against its acceptance command and "
        "report a precise verdict."
    ),
}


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
    ) -> None:
        self.workspace = Path(workspace).expanduser()
        self._home = Path(home).expanduser() if home is not None else None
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

        self.repository = self._repository_resolver(self.workspace)
        self.loaded: LoadedCodingConfig | None = None
        self.config: CodingConfig | None = None
        self.using_defaults = False
        self._builtin_agents: Mapping[str, OrchidAgentConfig] = {}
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
            self._output(f"{code}: {exc}")
            return exit_code_for(code)
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    async def _run(self) -> int:
        if self.repository is None:
            self._output(_not_git_message(self.workspace))
            return 2
        try:
            self._load_configuration()
        except CodingConfigError as exc:
            self._output(f"config_invalid: {exc}")
            return 2
        self._print_resolution()
        try:
            await self._open_store()
            await self._open_facade()
            await self._create_session()
            self._output(
                f"session {self._session.id} open on {self.repository}; lane: {self._lane}; store: {self._store_path()}"
            )
            await self._loop()
        finally:
            await self._shutdown()
        return 0

    async def _shutdown(self) -> None:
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
                self._output(f"warning: closing the coding facade failed: {exc}")
            self._facade_context = None
            self._facade = None
        if self._store is not None and self._store_opened:
            try:
                await self._store.close()
            except Exception as exc:  # noqa: BLE001 - shutdown must not hide the session outcome
                self._output(f"warning: closing the coding store failed: {exc}")
            self._store_opened = False

    # ── Configuration ─────────────────────────────────────────────────────

    def _load_configuration(self) -> None:
        try:
            loaded = self._config_loader(None, repository=self.repository, home=self._home)
        except CodingConfigError as exc:
            if "no coding configuration found" not in str(exc):
                raise
            loaded = self._builtin_configuration()
            self.using_defaults = True
        self.loaded = loaded
        self.config = loaded.config
        self._lane = loaded.config.interactive.default_mode
        if self._ask is None and self.repository is not None:
            self._ask = RepositoryAskResponder(
                self.repository,
                include=loaded.config.target.include,
                exclude=loaded.config.target.exclude,
            )

    def _builtin_configuration(self) -> LoadedCodingConfig:
        repository = self.repository
        assert repository is not None
        home = self._home or Path.home()
        config = CodingConfig(
            workspace=WorkspaceConfig(
                repository=repository,
                worktree_root=home / ".orchid" / "coding" / "worktrees",
            ),
            store=StoreConfig(path=home / ".orchid" / "coding" / "coding.db"),
            roles=RolesConfig(
                planner=RoleConfig(agent="planner"),
                implementer=RoleConfig(agent="implementer"),
                verifier=RoleConfig(agent="verifier"),
            ),
        )
        self._builtin_agents = {
            name: OrchidAgentConfig(description=f"Built-in coding {name}", prompt=prompt)
            for name, prompt in _BUILTIN_PROMPTS.items()
        }
        layers = (
            ConfigLayer("repository", (repository / REPOSITORY_CONFIG_NAMES[0]).resolve(), False),
            ConfigLayer("user", (home / USER_CONFIG_NAMES[0]).resolve(), False),
            ConfigLayer("defaults", None, False, applied=True, detail="built-in defaults"),
        )
        return LoadedCodingConfig(config=config, source_path=None, layers=layers)

    def _print_resolution(self) -> None:
        loaded = self.loaded
        assert loaded is not None
        if not loaded.config.interactive.show_resolution:
            return
        self._output(loaded.render_resolution())
        interactive = loaded.config.interactive
        self._output(
            "  interactive:"
            f" default_mode={interactive.default_mode}"
            f" confirm_task_start={interactive.confirm_task_start}"
            f" editor={interactive.editor}"
        )
        if self.using_defaults:
            self._output("  note: built-in role templates are bound to the framework default model")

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
        candidate: Any | None = self._initial_facade
        if candidate is None and self._facade_factory is not None:
            candidate = self._facade_factory()
        elif candidate is None and self.using_defaults:
            candidate = self._builtin_facade()
        elif candidate is None and self.config is not None and self.config.enabled:
            candidate = OrchidCodingAgent.from_config_path(
                None,
                repository=self.repository,
                home=self._home,
            )
        if candidate is None:
            return
        enter = getattr(candidate, "__aenter__", None)
        if enter is None:
            self._facade = candidate
            return
        try:
            self._facade = await enter()
        except Exception as exc:  # noqa: BLE001 - a broken task lane must not disable ask
            code = getattr(exc, "code", None) or "internal_error"
            self._output(f"task lane unavailable ({code}): {exc}")
            self._facade = None
            return
        self._facade_context = candidate

    def _builtin_facade(self) -> OrchidCodingAgent:
        assert self.config is not None
        assert self.repository is not None
        assert self._store is not None
        workspace = WorkspaceGit(
            repository=self.repository,
            worktree_root=self.config.workspace.worktree_root,
            base_ref=self.config.workspace.base_ref,
        )
        roles = resolve_roles(self.config, self._builtin_agents)
        return OrchidCodingAgent(
            config=self.config,
            roles=roles,
            store=self._store,
            workspace=workspace,
        )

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
            self._output(f"warning: could not persist the session: {exc}")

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
                raw = await self._read_line(f"[{self._lane}] ")
            except EOFError:
                self._output("end of input; asking about the session")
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
            return await task
        return await asyncio.to_thread(self._input, prompt)

    async def _pump_active_run(self) -> bool:
        """Keep reading input while the background coding run is active."""

        task = self._run_task
        assert task is not None
        await asyncio.sleep(0)
        if task.done():
            await self._finish_run_task(task)
            return self._quit_requested
        if self._pending_input is None:
            self._pending_input = asyncio.create_task(asyncio.to_thread(self._input, f"[{self._lane}] "))
        reader = self._pending_input
        done, _ = await asyncio.wait({reader, task}, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            if reader.done() and not reader.cancelled():
                self._pending_input = None
                try:
                    self._buffered_inputs.append(reader.result())
                except (EOFError, KeyboardInterrupt):
                    pass
                except Exception:  # noqa: BLE001, S110 - a failed reader must not hide the run result
                    pass
            await self._finish_run_task(task)
            return self._quit_requested
        self._pending_input = None
        try:
            raw = reader.result()
        except EOFError:
            self._output("end of input; asking about the session")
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

    async def _handle_line(self, text: str) -> bool:
        if text.startswith("!"):
            self._output(_SHELL_ESCAPE_MESSAGE)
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
            self._output("the ask lane is unavailable")
            return
        try:
            answer = await self._ask.answer(text)
        except Exception as exc:  # noqa: BLE001 - an ask failure must not become a run
            self._output(f"ask failed: {exc}")
            return
        self._output(answer)
        if _INSTRUCTION.search(text):
            self._output(
                "ask lane only: no coding run was started. Use /task <goal> when you want a run "
                "with a worktree, sandbox, diff approval and a kept branch."
            )

    async def _deliver_feedback(self, text: str) -> None:
        if self._active_run_id is None:
            return
        send = getattr(self._facade, "send_feedback", None) if self._facade is not None else None
        if not callable(send):
            self._output(
                "live feedback is not supported by this facade; this message was not sent and no "
                "second run was started. Wait for the run to pause, then reject with feedback from "
                "/approvals."
            )
            return
        try:
            await send(self._active_run_id, text)
        except Exception as exc:  # noqa: BLE001 - feedback is best effort, never a second run
            self._output(f"feedback was not delivered: {exc}")
            return
        self._output(f"feedback sent to run {self._active_run_id}")

    # ── Slash registry ────────────────────────────────────────────────────

    async def _slash(self, text: str) -> None:
        command, _, argument = text.partition(" ")
        name = command.lower()
        if name == "/task":
            await self._cmd_task(argument.strip())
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
            self._cmd_model()
        elif name == "/resume":
            await self._cmd_resume(argument.strip())
        elif name == "/quit":
            await self._quit()
        else:
            self._output(f"unknown command: {command}. Known commands: {', '.join(KNOWN_COMMANDS)}")

    async def _cmd_task(self, goal: str) -> None:
        if not goal:
            self._output("usage: /task <goal>")
            return
        if self._running:
            self._output("a coding run is already in progress; a second run was not started.")
            return
        if self._active_run_id is not None:
            self._output(
                f"a run is already active (run {self._active_run_id}); type feedback or use "
                "/approvals. A second run was not started."
            )
            return
        if self._facade is None:
            if self.config is not None and not self.config.enabled:
                self._output("the task lane is disabled by configuration (coding.enabled is false)")
                return
            self._output(
                "the task lane is unavailable: no coding configuration with roles and agents was "
                "loaded. The ask lane still works; create .orchid-coding.yaml or "
                "~/.orchid/coding/agents.yaml to enable runs."
            )
            return
        config = self.config
        assert config is not None
        self._output("task to start:")
        self._output(f"  goal: {goal}")
        self._output("  acceptance: (none provided; the planner derives per-task acceptance commands)")
        self._output("  target paths: (repository scope from target.include)")
        self._output("  constraints: (none)")
        self._output(f"  diff cap: {config.limits.max_diff_lines} lines")
        if config.interactive.confirm_task_start:
            answer = self._read_answer("Start this coding run? [y/N]: ")
            if answer is None:
                await self._switch_lane("ask")
                self._output("no confirmation was read; the run was not started and the ask lane is unchanged")
                return
            if answer.strip().lower() not in _YES:
                await self._switch_lane("ask")
                self._output("run not started; staying in the ask lane")
                return
        else:
            self._output("confirmation disabled by configuration; starting the run")
        await self._start_run(goal)

    async def _start_run(self, goal: str) -> None:
        assert self._facade is not None
        await self._switch_lane("task")
        await self._update_session(current_run_id=None)
        self._output("starting the coding run; the ask lane is paused until it completes or pauses")
        self._output(
            "type feedback while the run is active to steer the current task; if the run pauses, "
            "reject it with feedback from /approvals"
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
            self._output(f"run failed ({code}): {exc}")
            await self._switch_lane("ask")
            return
        self._task_run_id = run_id
        self._run_task = task
        if run_id is not None:
            self._current_run_id = run_id
            self._active_run_id = run_id
            await self._update_session(current_run_id=run_id)

    async def _finish_run_task(self, task: asyncio.Task[Any]) -> None:
        self._run_task = None
        self._running = False
        self._task_run_id = None
        resuming_run_id = self._resuming_run_id
        self._resuming_run_id = None
        try:
            result = await task
        except asyncio.CancelledError:
            self._active_run_id = None
            raise
        except Exception as exc:  # noqa: BLE001 - a run failure returns to the ask lane
            code = getattr(exc, "code", None) or "internal_error"
            if resuming_run_id is not None:
                self._current_run_id = resuming_run_id
                self._active_run_id = resuming_run_id
                await self._switch_lane("task")
                self._output(
                    f"resume failed ({code}): {exc}; run {resuming_run_id} remains paused; nothing was discarded"
                )
                self._output("use /approvals when you are ready to try again")
                return
            self._active_run_id = None
            self._output(f"run failed ({code}): {exc}")
            await self._switch_lane("ask")
            return
        await self._apply_run_result(result)
        if result.status == "paused":
            await self._handle_pending(result.run_id)
        else:
            await self._switch_lane("ask")
            self._output("back in the ask lane; /status and /diff keep the last run available")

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
        self._output(f"run {result.run_id} is {result.status}; the task lane is free")

    def _print_result(self, result: CodingRunResult) -> None:
        lines = [f"run {result.run_id}: {result.status}"]
        if result.branch:
            lines.append(f"  branch: {result.branch}")
        if result.head_sha:
            lines.append(f"  head: {result.head_sha}")
        if result.diff_stat:
            lines.append(f"  diff: {result.diff_stat}")
        if result.detail:
            lines.append(f"  detail: {result.detail}")
        if result.approval_id:
            lines.append(f"  approval: {result.approval_id}")
        self._output("\n".join(lines))

    async def _cmd_status(self) -> None:
        self._output(f"lane: {self._lane}")
        self._output(f"repository: {self.repository}")
        self._output(f"session: {self._session.id if self._session is not None else '(none)'}")
        self._output(f"current run: {self._current_run_id or '(none)'}")
        if self._current_run_id is None or self._facade is None:
            return
        try:
            result = await self._facade.status(self._current_run_id)
        except Exception as exc:  # noqa: BLE001 - /status is a read
            code = getattr(exc, "code", None) or "internal_error"
            self._output(f"status failed ({code}): {exc}")
            return
        self._print_result(result)
        if result.status in {"running", "paused"} and self._facade is not None:
            try:
                pending = await self._facade.pending_approval(self._current_run_id)
            except Exception:  # noqa: BLE001 - status stays readable if the approval read fails
                pending = None
            if pending is not None:
                self._output(f"pending approval: {pending.kind} — {pending.summary} (task {pending.task_id})")
        await self._release_terminal_active(result)
        if result.status == "paused":
            self._output("the run is paused; /approvals renders the pending decision")

    async def _cmd_diff(self) -> None:
        if self._current_run_id is None:
            self._output("no current run; start one with /task <goal>")
            return
        if self._facade is None:
            self._output("no coding facade is open, so no diff can be read")
            return
        try:
            result = await self._facade.status(self._current_run_id)
        except Exception as exc:  # noqa: BLE001 - /diff is a read
            code = getattr(exc, "code", None) or "internal_error"
            self._output(f"diff failed ({code}): {exc}")
            return
        self._output(result.diff.rstrip() if result.diff.strip() else "(no diff)")
        await self._release_terminal_active(result)

    async def _cmd_approvals(self) -> None:
        if self._current_run_id is None:
            self._output("no current run; start one with /task <goal>")
            return
        if self._facade is None:
            self._output("no coding facade is open, so there is no approval to render")
            return
        await self._handle_pending(self._current_run_id)

    def _cmd_quota(self) -> None:
        config = self.config
        if config is None:
            self._output("quota: (no configuration loaded)")
            return
        windows = ", ".join(config.quota.windows)
        self._output(f"quota windows: {windows}")
        if not config.quota.models:
            self._output("quota models: (none; usage is not capped)")
            return
        for model, entry in sorted(config.quota.models.items()):
            limits = ", ".join(f"{window}={limit}" for window, limit in sorted(entry.limits.items()))
            self._output(f"  {model}: role={entry.role} {limits}")
        self._output(f"on exhausted: {config.quota.on_exhausted}")

    def _cmd_workspace(self) -> None:
        config = self.config
        self._output(f"launch directory: {self.workspace}")
        self._output(f"repository: {self.repository}")
        self._output(
            f"config: {self.loaded.source_path if self.loaded and self.loaded.source_path else '(built-in defaults)'}"
        )
        self._output(f"store: {self._store_path()}")
        if config is not None:
            self._output(f"worktree root: {config.workspace.worktree_root}")
            self._output(f"base ref: {config.workspace.base_ref}")
        self._output(f"current run: {self._current_run_id or '(none)'}")

    def _cmd_model(self) -> None:
        roles = getattr(self._facade, "roles", None)
        if roles is not None:
            for role in ("planner", "implementer", "verifier"):
                resolved = roles.get(role)
                fallback = f" fallback={resolved.fallback_model}" if resolved.fallback_model else ""
                self._output(f"{role}: {resolved.agent} model={resolved.model}{fallback}")
            return
        config = self.config
        if config is None or config.roles is None:
            self._output("model: (no roles configured; the ask lane is deterministic and model-free)")
            return
        for role in ("planner", "implementer", "verifier"):
            self._output(f"{role}: agent={getattr(config.roles, role).agent} model=(resolved when the facade opens)")

    async def _cmd_resume(self, run_id: str) -> None:
        target = run_id or self._current_run_id
        if not target:
            self._output("usage: /resume <run-id> (or /resume after a run has been started)")
            return
        if self._facade is None:
            self._output("the task lane is unavailable: no coding facade is open")
            return
        if self._active_run_id is not None and self._active_run_id != target:
            self._output(f"run {self._active_run_id} is still active; finish or reject it first")
            return
        try:
            pending = await self._facade.pending_approval(target)
        except Exception as exc:  # noqa: BLE001 - a read failure must not change the session
            code = getattr(exc, "code", None) or "internal_error"
            self._output(f"resume failed ({code}): {exc}")
            return
        result = None
        if pending is None:
            try:
                result = await self._facade.status(target)
            except Exception as exc:  # noqa: BLE001 - a read failure must not change the session
                code = getattr(exc, "code", None) or "internal_error"
                self._output(f"resume failed ({code}): {exc}")
                return
            terminal = {"completed", "partial", "failed", "aborted", "cancelled"}
            if result.status in terminal:
                await self._release_terminal_active(result)
                self._output(f"run {target} is {result.status}; there is nothing to resume")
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
            self._output("the run is paused but no pending approval was found; use /status")
            return
        self._output(f"run {target} is {result.status}; type feedback or use /approvals.")

    async def _handle_pending(self, run_id: str) -> None:
        if self._facade is None:
            self._output("no coding facade is open, so there is no pending approval")
            return
        try:
            request = await self._facade.pending_approval(run_id)
        except Exception as exc:  # noqa: BLE001 - a read failure must not decide anything
            code = getattr(exc, "code", None) or "internal_error"
            self._output(f"approval read failed ({code}): {exc}")
            return
        if request is None:
            self._output("no pending approval was found for the run; use /status")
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
            self._output(f"approval handling failed ({code}): {exc}; run {run_id} remains paused")
            return
        if result is _RESUME_STARTED:
            return
        if result is None:
            self._output(f"run {run_id} remains paused; nothing was discarded")
            return
        await self._apply_run_result(result)
        if result.status == "paused":
            self._output("the run paused again; use /approvals for the next decision")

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
        self._output(f"resuming run {run_id}; type feedback while it is active")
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
                self._output("no keep/discard answer was read; the session was left open and was not discarded")
                return
            choice = answer.strip().lower()
            if choice in _KEEP:
                session = self._session.id if self._session is not None else "(none)"
                self._output(f"session {session} kept")
                return
            if choice in _DISCARD:
                session = self._session.id if self._session is not None else "(none)"
                await self._update_session(lane="discarded", current_run_id=None)
                self._output(f"session {session} discarded; runs and branches are kept")
                return
            self._output("choose keep or discard explicitly; nothing was assumed")

    def _read_answer(self, prompt: str) -> str | None:
        try:
            return self._input(prompt)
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
