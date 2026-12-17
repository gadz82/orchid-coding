"""``orchid coding`` commands over the in-process facade.

The Typer app is built by :func:`build_app` so tests and embedders can inject a
fake facade and fake read-only surfaces without Docker, a model or a coding
database. The host ``orchid-cli`` discovers the module-level ``app`` through the
``orchid_cli.commands`` entry point; this module imports neither the host CLI nor
the HTTP API.

Exit codes follow contracts §8: ``0`` success, ``1`` internal, ``2``
validation/config, ``3`` failed/partial/conflict, ``4`` timeout/deadline, ``5``
not found. Machine output is written with :func:`typer.echo` and contains no Rich
markup; ``--json`` is plain JSON.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import typer

from ..config.loader import CodingConfigError, LoadedCodingConfig, load_coding_config
from ..edit.ir import SymbolAnchor, SymbolEdit
from ..facade import OrchidCodingAgent, exit_code_for
from ..host.policy import HostToolPolicy
from ..quota.ledger import QuotaLedger
from ..report import (
    EnvSigningKeyProvider,
    FileOrEnvSigningKeyProvider,
    FileSigningKeyProvider,
    ReportIntegrityVerifier,
    VerificationResult,
)
from ..run.pause import CodingApprovalDecision
from ..run.session import CodingRunResult
from ..run.task import CodingTaskSpec
from ..store.sqlite import OrchidSQLiteCodingStore
from ..symbols import RepoMapBuilder, SymbolCache
from .progress import (
    DEFAULT_POLL_INTERVAL,
    iter_live_run_events,
    render_progress_event,
    watch_exit_code,
    watch_run,
)
from .render import (
    ColorMode,
    render_diff,
    render_error,
    render_markdown,
    render_metadata,
    render_repo_map,
    render_status,
    render_success,
)
from .theme import resolve_color_mode

__all__ = ["app", "build_app"]

COLOR_HELP = "Colour output: auto (default), always or never. --json output is always plain."
ColorOption = Annotated[str, typer.Option("--color", help=COLOR_HELP)]
OptionalColorOption = Annotated[str | None, typer.Option("--color", help=COLOR_HELP)]
FacadeFactory = Callable[[str | None, Path | None], Any]
ReplFactory = Callable[..., Any]
_REPORT_KEY_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _load_cli_config(config: str | None, repository: Path | None) -> LoadedCodingConfig:
    return load_coding_config(config, repository=repository)


def _default_facade(config: str | None, repository: Path | None) -> OrchidCodingAgent:
    return OrchidCodingAgent.from_config_path(config, repository=repository)


def _default_repl(workspace: Path, config_path: str | None = None, color_mode: ColorMode = "plain") -> Any:
    from .repl import CodingRepl

    return CodingRepl(workspace, config_path=config_path, color_mode=color_mode)


def _default_stream() -> Any:
    return sys.stdout


def _default_env() -> Mapping[str, str]:
    return os.environ


def _repo_map_stats(loaded: LoadedCodingConfig, budget: int | None) -> dict[str, int]:
    config = loaded.config
    del budget

    async def read() -> dict[str, int]:
        store = OrchidSQLiteCodingStore(config.store.path)
        await store.open()
        try:
            cache = SymbolCache(
                store,
                config.workspace.repository,
                max_entries=config.cache.max_entries,
            )
            builder = RepoMapBuilder(
                config.workspace.repository,
                include=config.target.include,
                exclude=config.target.exclude,
            )
            _repo_map, stats = await builder.build_with_cache(
                cache=cache,
                max_entries=config.cache.max_entries,
            )
            return dict(stats)
        finally:
            await store.close()

    try:
        return asyncio.run(read())
    except (OSError, ValueError, RuntimeError) as exc:
        raise CodingConfigError(f"cannot read the repository map stats: {exc}") from exc


def _repo_map_text(loaded: LoadedCodingConfig, budget: int | None) -> str:
    config = loaded.config
    token_budget = budget or int(config.context.total_tokens * config.context.shares.repo_map)
    try:
        builder = RepoMapBuilder(
            config.workspace.repository,
            include=config.target.include,
            exclude=config.target.exclude,
        )
    except (OSError, ValueError) as exc:
        raise CodingConfigError(f"cannot read the repository map: {exc}") from exc
    try:
        repo_map = asyncio.run(builder.build(cache=None))
    except (OSError, ValueError) as exc:
        raise CodingConfigError(f"cannot read the repository map: {exc}") from exc
    return repo_map.render(token_budget=token_budget)


def _quota_rows(loaded: LoadedCodingConfig, window: str) -> list[dict[str, Any]]:
    config = loaded.config
    if not config.quota.models or not config.store.path.exists():
        return []

    async def read() -> list[dict[str, Any]]:
        store = OrchidSQLiteCodingStore(config.store.path)
        await store.open()
        try:
            ledger = QuotaLedger(
                store,
                models=config.quota.models,
                windows=tuple(config.quota.windows),
                on_exhausted=config.quota.on_exhausted,
            )
            usage = await ledger.usage()
        finally:
            await store.close()
        rows = [
            {
                "model": state.model,
                "role": "all",
                "window": state.kind,
                "used_tokens": state.used_tokens,
                "limit": state.limit,
                "remaining": state.remaining_tokens,
                "calls": state.calls,
                "estimated": state.estimated,
            }
            for state in usage
            if state.kind == window
        ]
        return sorted(rows, key=lambda row: (row["model"], row["role"]))

    return asyncio.run(read())


def _host_tool_rows(loaded: LoadedCodingConfig) -> list[dict[str, Any]]:
    policy = HostToolPolicy.from_config(loaded.config)
    disabled = {item.name: item for item in policy.disabled}
    rows: list[dict[str, Any]] = []
    for tool in policy.declared:
        problem = disabled.get(tool.name)
        rows.append(
            {
                "name": tool.name,
                "ready": problem is None,
                "code": problem.code if problem is not None else None,
                "detail": problem.detail if problem is not None else "",
                "sha256": tool.executable_sha256,
            }
        )
    return rows


@dataclass(frozen=True)
class CliSurfaces:
    """Read-only command surfaces; tests replace every entry."""

    load_config: Callable[[str | None, Path | None], LoadedCodingConfig] = _load_cli_config
    repo_map: Callable[[LoadedCodingConfig, int | None], str] = _repo_map_text
    repo_map_stats: Callable[[LoadedCodingConfig, int | None], dict[str, int]] | None = None
    quota: Callable[[LoadedCodingConfig, str], list[dict[str, Any]]] = _quota_rows
    host_tools: Callable[[LoadedCodingConfig], list[dict[str, Any]]] = _host_tool_rows
    stream: Callable[[], Any] = _default_stream
    env: Callable[[], Mapping[str, str]] = _default_env
    progress_poll_interval: float = DEFAULT_POLL_INTERVAL
    progress_sleep: Callable[[float], Any] | None = None


def _source_value(source: Any) -> Any:
    return source() if callable(source) else source


def _resolve_cli_color(color: str | None, surfaces: CliSurfaces, *, json_output: bool = False) -> ColorMode:
    choice = (color if color is not None else "auto").strip().lower()
    if choice not in {"auto", "always", "never"}:
        _fail("config_invalid", "--color must be 'auto', 'always' or 'never'", json_output=json_output)
    mode = resolve_color_mode(choice, stream=_source_value(surfaces.stream), env=_source_value(surfaces.env))
    return "plain" if json_output else mode


def _effective_color(color: str | None, ctx: typer.Context | None = None) -> str:
    if color is not None:
        return color
    obj = getattr(ctx, "obj", None) if ctx is not None else None
    if isinstance(obj, Mapping):
        value = obj.get("color")
        if isinstance(value, str):
            return value
    return "auto"


def _accepts_keyword(callable_obj: Any, name: str) -> bool:
    try:
        parameters = inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return False
    if name in parameters:
        return True
    return any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())


def _invoke_repl(start_repl: ReplFactory, target: Path, config: str | None, color_mode: ColorMode) -> Any:
    kwargs: dict[str, Any] = {}
    if config is not None:
        kwargs["config_path"] = config
    if _accepts_keyword(start_repl, "color_mode"):
        kwargs["color_mode"] = color_mode
    return start_repl(target, **kwargs)


def build_app(
    facade_factory: FacadeFactory | None = None,
    *,
    surfaces: CliSurfaces | None = None,
    repl_factory: ReplFactory | None = None,
) -> typer.Typer:
    """Build the Typer app; the entry point uses the default factories and surfaces."""

    factory = facade_factory or _default_facade
    start_repl = repl_factory or _default_repl
    read_only = surfaces or CliSurfaces()
    # No arguments is the documented interactive entry point, not help output;
    # the callback runs only when no subcommand was named.
    app = typer.Typer(
        name="coding",
        help="Sandboxed coding runs: execute, inspect, approve and report. Use --color auto|always|never for human output; --json is always plain.",
        epilog=(
            "Examples:\n"
            '  orchid coding run --goal "Fix the parser" --accept "pytest -q"\n'
            "  orchid coding status RUN_ID --color always\n"
            "  orchid coding interactive --workspace .   (/help lists slash commands)"
        ),
        no_args_is_help=False,
    )
    host_tools_app = typer.Typer(name="host-tools", help="Inspect declared host tools.")
    app.add_typer(host_tools_app, name="host-tools")
    memory_app = typer.Typer(name="memory", help="Inspect and decide promoted memory proposals.")
    app.add_typer(memory_app, name="memory")

    def launch_repl(workspace: Path | None, config: str | None = None, color: str = "auto") -> None:
        target = Path(workspace).expanduser() if workspace is not None else Path.cwd()
        code = 0
        color_mode = _resolve_cli_color(color, read_only)
        try:
            repl = _invoke_repl(start_repl, target, config, color_mode)
            code = repl.run()
        except typer.Exit:
            raise
        except Exception as exc:  # noqa: BLE001 - the CLI boundary maps every error to an exit code
            code = getattr(exc, "code", None)
            if not isinstance(code, str) or not code:
                code = "internal_error"
            _fail(code, str(exc) or type(exc).__name__, json_output=False, color_mode=color_mode)
        if code:
            raise typer.Exit(code=int(code))

    @app.callback(invoke_without_command=True)
    def coding_command(
        ctx: typer.Context,
        workspace: Annotated[
            Path | None, typer.Option("--workspace", "-w", help="Start the session on this directory.")
        ] = None,
        config: Annotated[
            str | None,
            typer.Option("--config", help="Path to the coding/agents YAML; omit to resolve layers."),
        ] = None,
        color: ColorOption = "auto",
    ) -> None:
        """Start the interactive session when no subcommand is given.

        Examples:
          orchid coding
          orchid coding --color always --workspace .
        """

        _resolve_cli_color(color, read_only)
        ctx.obj = {"color": color}
        if ctx.invoked_subcommand is None:
            launch_repl(workspace, config, color)

    @app.command("interactive")
    def interactive_command(
        ctx: typer.Context,
        workspace: Annotated[
            Path | None, typer.Option("--workspace", "-w", help="Start the session on this directory.")
        ] = None,
        config: Annotated[
            str | None,
            typer.Option("--config", help="Path to the coding/agents YAML; omit to resolve layers."),
        ] = None,
        color: OptionalColorOption = None,
    ) -> None:
        """Start the interactive session explicitly.

        Examples:
          orchid coding interactive
          orchid coding interactive --config agents.yaml --color never
        """

        launch_repl(workspace, config, _effective_color(color, ctx))

    @app.command("run")
    def run_command(
        ctx: typer.Context,
        config: Annotated[
            str | None,
            typer.Option(
                "--config",
                help="Path to the coding/agents YAML; omit to resolve repository/user/preset layers.",
            ),
        ] = None,
        goal: Annotated[str | None, typer.Option("--goal", "-g", help="The task goal.")] = None,
        accept: Annotated[list[str] | None, typer.Option("--accept", help="Acceptance command; repeatable.")] = None,
        target: Annotated[list[str] | None, typer.Option("--target", help="Target path; repeatable.")] = None,
        constraint: Annotated[list[str] | None, typer.Option("--constraint", help="Constraint; repeatable.")] = None,
        task_file: Annotated[
            Path | None, typer.Option("--task-file", help="Read the goal from a markdown file.")
        ] = None,
        repository: Annotated[
            Path | None, typer.Option("--repository", "-r", help="Override the target repository.")
        ] = None,
        async_submit: Annotated[bool, typer.Option("--async", help="Commit a signal and return the run id.")] = False,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """Start a coding run, or submit it asynchronously.

        Examples:
          orchid coding run --goal "Fix the parser" --accept "pytest -q"
          orchid coding run --goal "Fix" --async --json
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)
        effective_goal = _goal_from_options(goal, task_file, json_output=json_output, color_mode=color_mode)
        spec = _spec_from_options(
            effective_goal,
            accept or (),
            target or (),
            constraint or (),
            json_output=json_output,
            color_mode=color_mode,
        )

        async def action(coder: Any) -> None:
            if async_submit:
                run_id = await coder.submit(spec)
                if json_output:
                    typer.echo(json.dumps({"run_id": run_id, "status": "submitted"}, sort_keys=True))
                else:
                    typer.echo(render_success(run_id, mode=color_mode))
                return
            if not json_output and callable(getattr(coder, "start_run_task", None)) and _has_event_stream(coder):
                result = await _run_sync_with_progress(
                    coder,
                    spec,
                    color_mode=color_mode,
                    poll_interval=read_only.progress_poll_interval,
                    sleep=read_only.progress_sleep,
                )
            else:
                result = await coder.run(spec)
            _print_result(result, json_output=json_output, color_mode=color_mode)
            code = _result_exit_code(result)
            if code:
                raise typer.Exit(code=code)

        _execute(factory, config, repository, action, json_output=json_output, color_mode=color_mode)

    @app.command("watch")
    def watch_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id to follow.")],
        ctx: typer.Context,
        after: Annotated[int, typer.Option("--after", help="Initial event cursor (non-negative integer).")] = 0,
        config: Annotated[
            str | None,
            typer.Option("--config", "-c", help="Path to the coding/agents YAML; omit to resolve layers."),
        ] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Emit canonical JSON-lines.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """Attach to a run's event stream and print progress until it ends.

        Examples:
          orchid coding watch RUN_ID
          orchid coding watch RUN_ID --after 4 --json
          orchid coding watch RUN_ID --color never
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)
        if after < 0:
            _fail(
                "config_invalid",
                "--after must be a non-negative integer",
                json_output=json_output,
                color_mode=color_mode,
            )

        async def action(coder: Any) -> None:
            code = await watch_run(
                coder,
                run_id,
                after=after,
                json_output=json_output,
                color_mode=color_mode,
                emit=typer.echo,
            )
            if code:
                raise typer.Exit(code=code)

        _execute(
            factory,
            config,
            None,
            action,
            json_output=json_output,
            color_mode=color_mode,
            interrupt_exit=0,
        )

    @app.command("status")
    def status_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id.")],
        ctx: typer.Context,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """Print the durable run status.

        Examples:
          orchid coding status RUN_ID
          orchid coding status RUN_ID --json
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)

        async def action(coder: Any) -> None:
            result = await coder.status(run_id)
            _print_result(result, json_output=json_output, color_mode=color_mode)

        _execute(factory, config, None, action, json_output=json_output, color_mode=color_mode)

    @app.command("show")
    def show_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id.")],
        ctx: typer.Context,
        diff: Annotated[bool, typer.Option("--diff", help="Print the accumulated diff.")] = False,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """Show a run, optionally with its diff.

        Examples:
          orchid coding show RUN_ID
          orchid coding show RUN_ID --diff --color never
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)

        async def action(coder: Any) -> None:
            result = await coder.status(run_id)
            _print_result(result, json_output=json_output, include_diff=diff, color_mode=color_mode)
            if diff and not json_output:
                if result.diff:
                    typer.echo(render_diff(result.diff, mode=color_mode))
                else:
                    typer.echo(render_metadata("(no diff)", mode=color_mode))

        _execute(factory, config, None, action, json_output=json_output, color_mode=color_mode)

    @app.command("approve")
    def approve_command(
        run_id: Annotated[str, typer.Argument(help="The paused coding run id.")],
        ctx: typer.Context,
        decision: Annotated[str, typer.Option("--decision", help="approve or edit.")] = "approve",
        edits: Annotated[Path | None, typer.Option("--edits", help="JSON file with pre-formed SymbolEdits.")] = None,
        remember: Annotated[bool, typer.Option("--remember", help="Suppress later requests of the same kind.")] = False,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """Approve a pending request, or apply corrected edits.

        Examples:
          orchid coding approve RUN_ID
          orchid coding approve RUN_ID --decision edit --edits corrections.json
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)
        chosen = decision.strip().lower()
        if chosen not in {"approve", "edit"}:
            _fail(
                "config_invalid",
                "--decision must be 'approve' or 'edit'",
                json_output=json_output,
                color_mode=color_mode,
            )
        if chosen == "edit":
            if edits is None:
                _fail(
                    "config_invalid",
                    "--decision edit needs --edits FILE",
                    json_output=json_output,
                    color_mode=color_mode,
                )
            corrected = _load_edits(edits, json_output=json_output, color_mode=color_mode)
        else:
            if edits is not None:
                _fail(
                    "config_invalid",
                    "only --decision edit accepts --edits",
                    json_output=json_output,
                    color_mode=color_mode,
                )
            corrected = ()
        approval = CodingApprovalDecision(decision=chosen, edits=corrected, remember=remember)  # type: ignore[arg-type]

        async def action(coder: Any) -> None:
            result = await coder.resume(run_id, approval)
            _print_result(result, json_output=json_output, color_mode=color_mode)
            code = _result_exit_code(result)
            if code:
                raise typer.Exit(code=code)

        _execute(factory, config, None, action, json_output=json_output, color_mode=color_mode)

    @app.command("reject")
    def reject_command(
        run_id: Annotated[str, typer.Argument(help="The paused coding run id.")],
        feedback: Annotated[str, typer.Option("--feedback", help="What the next attempt must change.")],
        ctx: typer.Context,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """Reject a pending request with feedback for the next attempt.

        Examples:
          orchid coding reject RUN_ID --feedback "use the existing helper"
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)
        approval = CodingApprovalDecision(decision="reject", feedback=feedback)

        async def action(coder: Any) -> None:
            result = await coder.resume(run_id, approval)
            _print_result(result, json_output=json_output, color_mode=color_mode)
            code = _result_exit_code(result)
            if code:
                raise typer.Exit(code=code)

        _execute(factory, config, None, action, json_output=json_output, color_mode=color_mode)

    @app.command("abort")
    def abort_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id.")],
        ctx: typer.Context,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """Cancel a run; the branch and its commits are kept.

        Examples:
          orchid coding abort RUN_ID
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)

        async def action(coder: Any) -> None:
            await coder.abort(run_id)
            if json_output:
                typer.echo(json.dumps({"run_id": run_id, "status": "aborted"}, sort_keys=True))
            else:
                typer.echo(render_success(f"aborted: {run_id}", mode=color_mode))

        _execute(factory, config, None, action, json_output=json_output, color_mode=color_mode)

    @app.command("feedback")
    def feedback_command(
        run_id: Annotated[str, typer.Argument(help="The active coding run id.")],
        message: Annotated[str, typer.Argument(help="Typed steering for the active task.")],
        ctx: typer.Context,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        idempotency_key: Annotated[
            str | None,
            typer.Option("--idempotency-key", help="Repeating the same key delivers the feedback once."),
        ] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """Send typed feedback to the active task without starting a new run.

        Examples:
          orchid coding feedback RUN_ID "use the existing helper"
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)

        async def action(coder: Any) -> None:
            if idempotency_key is None:
                await coder.send_feedback(run_id, message)
            else:
                await coder.send_feedback(run_id, message, idempotency_key=idempotency_key)
            if json_output:
                typer.echo(json.dumps({"run_id": run_id, "status": "feedback_sent"}, sort_keys=True))
            else:
                typer.echo(render_success(f"feedback sent: {run_id}", mode=color_mode))

        _execute(factory, config, None, action, json_output=json_output, color_mode=color_mode)

    @app.command("report")
    def report_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id.")],
        ctx: typer.Context,
        output: Annotated[str, typer.Option("--output", help="md or json.")] = "md",
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        color: OptionalColorOption = None,
    ) -> None:
        """Render the run report for review.

        Examples:
          orchid coding report RUN_ID
          orchid coding report RUN_ID --output json
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only)
        chosen = output.strip().lower()
        if chosen not in {"md", "json"}:
            _fail("config_invalid", "--output must be 'md' or 'json'", json_output=False, color_mode=color_mode)
        json_output = chosen == "json"
        effective_mode: ColorMode = "plain" if json_output else color_mode

        async def action(coder: Any) -> None:
            report = await coder.report(run_id)
            if json_output:
                typer.echo(report.to_json())
            else:
                typer.echo(render_markdown(report.markdown, mode=effective_mode))

        _execute(factory, config, None, action, json_output=json_output, color_mode=effective_mode)

    @app.command("verify")
    def verify_command(
        ctx: typer.Context,
        path: Annotated[Path, typer.Argument(help="Report file (.md or .json) to verify.")],
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        key_file: Annotated[
            Path | None,
            typer.Option("--key-file", help="Signing key file for signed reports (wins over --key-env)."),
        ] = None,
        key_env: Annotated[
            str | None,
            typer.Option("--key-env", help="Environment variable holding the signing key."),
        ] = None,
        key_id: Annotated[
            str | None,
            typer.Option("--key-id", help="Expected signing key id/fingerprint."),
        ] = None,
        color: OptionalColorOption = None,
    ) -> None:
        """Verify a report digest and optional HMAC-SHA256 signature.

        Examples:
          orchid coding verify ~/.orchid/coding/reports/run-1.md
          orchid coding verify run-1.md --key-file signing.key --json
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)
        if key_env is not None and _REPORT_KEY_ENV.fullmatch(key_env.strip()) is None:
            _fail(
                "config_invalid",
                "--key-env must be an environment identifier (A-Za-z0-9_)",
                json_output=json_output,
                color_mode=color_mode,
            )
        if key_id is not None and not key_id.strip():
            _fail("config_invalid", "--key-id must be non-blank", json_output=json_output, color_mode=color_mode)
        if not path.exists():
            _fail(
                "report_not_found",
                f"report file {path} was not found",
                json_output=json_output,
                color_mode=color_mode,
            )
        if not path.is_file():
            _fail(
                "report_not_found",
                f"report path {path} is not a file",
                json_output=json_output,
                color_mode=color_mode,
            )
        environment = _source_value(read_only.env)
        provider: Any
        if key_file is not None:
            provider = FileSigningKeyProvider(key_file)
        elif key_env is not None:
            provider = EnvSigningKeyProvider(key_env.strip(), environ=environment)
        else:
            provider = FileOrEnvSigningKeyProvider(environ=environment)
        verifier = ReportIntegrityVerifier()
        expected_key_id = key_id.strip() if key_id is not None else None
        try:
            result = verifier.verify_file(path, key_provider=provider, key_id=expected_key_id)
        except FileNotFoundError:
            _fail(
                "report_not_found",
                f"report file {path} was not found",
                json_output=json_output,
                color_mode=color_mode,
            )
            raise AssertionError("unreachable") from None
        except UnicodeDecodeError:
            result = VerificationResult(
                valid=False,
                signed=False,
                code="report_integrity_invalid",
                detail="report file is not valid UTF-8",
            )
        except OSError as exc:
            _fail(
                "report_not_found",
                f"cannot read report file {path}: {exc}",
                json_output=json_output,
                color_mode=color_mode,
            )
            raise AssertionError("unreachable") from None
        if json_output:
            typer.echo(json.dumps(result.to_dict(), sort_keys=True))
        elif result.valid:
            kind = "signed" if result.signed else "unsigned"
            key = ""
            if result.signed and result.integrity.get("key_id"):
                key = f", key_id={result.integrity.get('key_id')}"
            typer.echo(render_success(f"valid {kind} report: {result.run_id} ({result.version}{key})", mode=color_mode))
        else:
            typer.echo(
                render_error(
                    result.code or "report_integrity_invalid",
                    result.detail or "report verification failed",
                    mode=color_mode,
                ),
                err=True,
            )
        if not result.valid:
            raise typer.Exit(code=exit_code_for(result.code))

    @app.command("map")
    def map_command(
        ctx: typer.Context,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        budget: Annotated[int | None, typer.Option("--budget", help="Token budget for the rendered map.")] = None,
        stats: Annotated[
            bool,
            typer.Option("--stats", help="Print incremental cache stats (no file content)."),
        ] = False,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON stats with --stats.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """Print the repository map (signatures only) or cache stats.

        Examples:
          orchid coding map --budget 4000
          orchid coding map --stats --json
        """

        color_mode = _resolve_cli_color(
            _effective_color(color, ctx),
            read_only,
            json_output=json_output and stats,
        )
        loaded = _surface(
            lambda: read_only.load_config(config, None),
            json_output=json_output and stats,
            color_mode=color_mode,
        )
        if budget is not None and budget <= 0:
            _fail(
                "config_invalid",
                "--budget must be positive",
                json_output=json_output and stats,
                color_mode=color_mode,
            )
        if stats:
            stats_fn = read_only.repo_map_stats or _repo_map_stats
            values = _surface(
                lambda: stats_fn(loaded, budget),
                json_output=json_output,
                color_mode=color_mode,
            )
            if json_output:
                typer.echo(json.dumps(values, sort_keys=True))
                return
            keys = ("hits", "misses", "entries", "parsed", "evicted", "reused", "deleted")
            ordered = {key: values[key] for key in keys if key in values}
            for key, value in values.items():
                if key not in ordered:
                    ordered[key] = value
            typer.echo(" ".join(f"{key}={value}" for key, value in ordered.items()))
            return
        rendered = _surface(lambda: read_only.repo_map(loaded, budget), color_mode=color_mode)
        typer.echo(render_repo_map(rendered, mode=color_mode))

    @app.command("quota")
    def quota_command(
        ctx: typer.Context,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        window: Annotated[str, typer.Option("--window", help="5h, week or month.")] = "5h",
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """Print token utilisation for one window.

        Examples:
          orchid coding quota --window week
          orchid coding quota --json
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)
        chosen = window.strip().lower()
        if chosen not in {"5h", "week", "month"}:
            _fail(
                "config_invalid",
                "--window must be '5h', 'week' or 'month'",
                json_output=json_output,
                color_mode=color_mode,
            )
        loaded = _surface(
            lambda: read_only.load_config(config, None),
            json_output=json_output,
            color_mode=color_mode,
        )
        rows = _surface(lambda: read_only.quota(loaded, chosen), json_output=json_output, color_mode=color_mode)
        if json_output:
            typer.echo(json.dumps(rows, sort_keys=True))
            return
        if not rows:
            typer.echo(render_metadata(f"no quota usage recorded for window {chosen}", mode=color_mode))
            return
        for row in rows:
            limit = row.get("limit")
            remaining = row.get("remaining")
            typer.echo(
                render_metadata(
                    f"{row.get('model')} {row.get('role')} {row.get('window')} "
                    f"used={row.get('used_tokens')} limit={limit if limit is not None else 'unbounded'} "
                    f"remaining={remaining if remaining is not None else 'unbounded'} "
                    f"calls={row.get('calls')} estimated={row.get('estimated')}",
                    mode=color_mode,
                )
            )

    @memory_app.callback()
    def memory_group(
        ctx: typer.Context,
        color: OptionalColorOption = None,
    ) -> None:
        parent = ctx.obj if isinstance(ctx.obj, Mapping) else {}
        chosen = color if color is not None else str(parent.get("color", "auto"))
        _resolve_cli_color(chosen, read_only)
        ctx.obj = {**parent, "color": chosen}

    @memory_app.command("list")
    def memory_list_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id whose tenant memory is listed.")],
        ctx: typer.Context,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """List memory rows visible to the run tenant.

        Examples:
          orchid coding memory list RUN_ID
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)

        async def action(coder: Any) -> None:
            items = await coder.proposals(run_id)
            rows = [_memory_payload(item) for item in items]
            if json_output:
                typer.echo(json.dumps(rows, sort_keys=True))
                return
            if not rows:
                typer.echo(render_metadata("no memory rows", mode=color_mode))
                return
            for row in rows:
                typer.echo(
                    render_metadata(
                        f"{row.get('id')} [{row.get('status')}] scope={row.get('scope')} "
                        f"tenant={row.get('tenant_key')} {row.get('statement')}",
                        mode=color_mode,
                    )
                )

        _execute(factory, config, None, action, json_output=json_output, color_mode=color_mode)

    @memory_app.command("approve")
    def memory_approve_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id.")],
        memory_id: Annotated[str, typer.Argument(help="The memory row id.")],
        ctx: typer.Context,
        feedback: Annotated[str | None, typer.Option("--feedback", help="Optional decision note.")] = None,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """Approve one proposed or conflicted memory row.

        Examples:
          orchid coding memory approve RUN_ID MEMORY_ID
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)

        async def action(coder: Any) -> None:
            item = await coder.decide_memory(run_id, memory_id, approve=True, feedback=feedback)
            _print_memory(item, json_output=json_output, color_mode=color_mode)

        _execute(factory, config, None, action, json_output=json_output, color_mode=color_mode)

    @memory_app.command("reject")
    def memory_reject_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id.")],
        memory_id: Annotated[str, typer.Argument(help="The memory row id.")],
        ctx: typer.Context,
        feedback: Annotated[str | None, typer.Option("--feedback", help="Optional decision note.")] = None,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """Reject one proposed or conflicted memory row.

        Examples:
          orchid coding memory reject RUN_ID MEMORY_ID
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)

        async def action(coder: Any) -> None:
            item = await coder.decide_memory(run_id, memory_id, approve=False, feedback=feedback)
            _print_memory(item, json_output=json_output, color_mode=color_mode)

        _execute(factory, config, None, action, json_output=json_output, color_mode=color_mode)

    @host_tools_app.callback()
    def host_tools_group(
        ctx: typer.Context,
        color: OptionalColorOption = None,
    ) -> None:
        parent = ctx.obj if isinstance(ctx.obj, Mapping) else {}
        chosen = color if color is not None else str(parent.get("color", "auto"))
        _resolve_cli_color(chosen, read_only)
        ctx.obj = {**parent, "color": chosen}

    @host_tools_app.command("list")
    def host_tools_list_command(
        ctx: typer.Context,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
        color: OptionalColorOption = None,
    ) -> None:
        """List the declared host tools and their hash status.

        Examples:
          orchid coding host-tools list
        """

        color_mode = _resolve_cli_color(_effective_color(color, ctx), read_only, json_output=json_output)
        loaded = _surface(
            lambda: read_only.load_config(config, None),
            json_output=json_output,
            color_mode=color_mode,
        )
        rows = _surface(lambda: read_only.host_tools(loaded), json_output=json_output, color_mode=color_mode)
        if json_output:
            typer.echo(json.dumps(rows, sort_keys=True))
            return
        if not rows:
            typer.echo(render_metadata("no host tools declared", mode=color_mode))
            return
        for row in rows:
            state = "ready" if row.get("ready") else f"disabled ({row.get('code')}: {row.get('detail')})"
            typer.echo(
                render_metadata(
                    f"{row.get('name')}: {state} sha256={str(row.get('sha256'))[:12]}",
                    mode=color_mode,
                )
            )

    return app


def _memory_payload(item: Any) -> dict[str, Any]:
    def get(name: str, default: Any = None) -> Any:
        if isinstance(item, Mapping):
            return item.get(name, default)
        return getattr(item, name, default)

    evidence = get("evidence", ()) or ()
    provenance = get("provenance", ()) or ()
    return {
        "id": get("id"),
        "scope": get("scope"),
        "status": get("status"),
        "statement": get("statement"),
        "tenant_key": get("tenant_key"),
        "confidence": get("confidence"),
        "evidence": [dict(entry) if isinstance(entry, Mapping) else entry for entry in evidence],
        "provenance": list(provenance),
        "expires_at": get("expires_at"),
    }


def _print_memory(item: Any, *, json_output: bool, color_mode: ColorMode = "plain") -> None:
    row = _memory_payload(item)
    if json_output:
        typer.echo(json.dumps(row, sort_keys=True))
        return
    typer.echo(
        render_metadata(
            f"{row.get('id')} [{row.get('status')}] scope={row.get('scope')} {row.get('statement')}",
            mode=color_mode,
        )
    )


def _goal_from_options(
    goal: str | None,
    task_file: Path | None,
    *,
    json_output: bool,
    color_mode: ColorMode = "plain",
) -> str:
    text = goal
    if task_file is not None:
        try:
            file_text = task_file.read_text(encoding="utf-8")
        except OSError as exc:
            _fail(
                "config_invalid",
                f"cannot read --task-file {task_file}: {exc}",
                json_output=json_output,
                color_mode=color_mode,
            )
        if not text or not text.strip():
            text = file_text
    if not text or not text.strip():
        _fail(
            "config_invalid",
            "run needs --goal or a non-empty --task-file",
            json_output=json_output,
            color_mode=color_mode,
        )
    return text


def _spec_from_options(
    goal: str,
    accept: Sequence[str],
    target: Sequence[str],
    constraint: Sequence[str],
    *,
    json_output: bool,
    color_mode: ColorMode = "plain",
) -> CodingTaskSpec:
    try:
        return CodingTaskSpec(
            goal=goal,
            acceptance=tuple(accept),
            target_paths=tuple(target),
            constraints=tuple(constraint),
        )
    except ValueError as exc:
        _fail("config_invalid", str(exc), json_output=json_output, color_mode=color_mode)
        raise AssertionError("unreachable") from exc


def _execute(
    factory: FacadeFactory,
    config: str | None,
    repository: Path | None,
    action: Callable[[Any], Any],
    *,
    json_output: bool,
    color_mode: ColorMode = "plain",
    interrupt_exit: int | None = None,
) -> Any:
    try:
        facade = factory(config, repository)
        return asyncio.run(_with_facade(facade, action))
    except typer.Exit:
        raise
    except KeyboardInterrupt:
        if interrupt_exit is not None:
            raise typer.Exit(code=interrupt_exit) from None
        raise
    except asyncio.CancelledError:
        if interrupt_exit is not None:
            raise typer.Exit(code=interrupt_exit) from None
        raise
    except Exception as exc:  # noqa: BLE001 - the CLI boundary maps every error to an exit code
        code = getattr(exc, "code", None)
        if not isinstance(code, str) or not code:
            code = "internal_error"
        _fail(code, str(exc) or type(exc).__name__, json_output=json_output, color_mode=color_mode)


async def _with_facade(facade: Any, action: Callable[[Any], Any]) -> Any:
    async with facade as coder:
        return await action(coder)


def _surface(action: Callable[[], Any], *, json_output: bool = False, color_mode: ColorMode = "plain") -> Any:
    try:
        return action()
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001 - a read-only surface has the same exit contract
        code = getattr(exc, "code", None)
        if not isinstance(code, str) or not code:
            code = "internal_error"
        _fail(code, str(exc) or type(exc).__name__, json_output=json_output, color_mode=color_mode)


def _fail(code: str, message: str, *, json_output: bool, color_mode: ColorMode = "plain") -> None:
    if json_output:
        typer.echo(json.dumps({"error": code, "message": message}, sort_keys=True), err=True)
    else:
        typer.echo(render_error(code, message, mode=color_mode), err=True)
    raise typer.Exit(code=exit_code_for(code))


def _result_exit_code(result: CodingRunResult) -> int:
    # A deadline is reported as an aborted run by the session. A paused run can
    # mention a path containing "deadline"; it is resumable and exits 0.
    return watch_exit_code(result.status, result.detail)


def _has_event_stream(coder: Any) -> bool:
    return callable(getattr(coder, "watch_events", None)) or callable(getattr(coder, "run_events", None))


def _event_seq(envelope: Any) -> int | None:
    raw = envelope.get("seq") if isinstance(envelope, Mapping) else getattr(envelope, "seq", None)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return None
    return raw


async def _run_sync_with_progress(
    coder: Any,
    spec: CodingTaskSpec,
    *,
    color_mode: ColorMode,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    sleep: Callable[[float], Any] | None = None,
) -> CodingRunResult:
    """Start the live run task and stream bounded progress lines while it runs."""

    run_id, task = coder.start_run_task(spec)
    state = {"cursor": 0}

    def emit(envelope: Any) -> None:
        try:
            seq = _event_seq(envelope)
            if seq is None or seq <= state["cursor"]:
                return
            state["cursor"] = seq
            typer.echo(render_progress_event(envelope, mode=color_mode))
        except Exception:  # noqa: BLE001 - rendering must never change the run outcome
            return

    async def consume() -> None:
        try:
            async for envelope in iter_live_run_events(
                coder,
                run_id,
                poll_interval=poll_interval,
                sleep=sleep,
                keep_going=lambda: not task.done(),
            ):
                emit(envelope)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - progress is best effort and never changes the run
            return

    reader = asyncio.create_task(consume())
    await asyncio.sleep(0)
    try:
        result = await task
    finally:
        if not reader.done():
            reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await reader
        await _drain_sync_progress(coder, run_id, state, emit)
    return result


async def _drain_sync_progress(coder: Any, run_id: str, state: dict[str, int], emit: Callable[[Any], None]) -> None:
    drain = getattr(coder, "run_events", None)
    if not callable(drain):
        return
    try:
        events = drain(run_id, after=state["cursor"])
        if inspect.isawaitable(events):
            events = await events
        if hasattr(events, "__aiter__"):
            async for envelope in events:
                emit(envelope)
        elif events is not None:
            for envelope in events:
                emit(envelope)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - final drain is best effort
        return


def _result_payload(result: CodingRunResult, *, include_diff: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "run_id": result.run_id,
        "status": result.status,
        "branch": result.branch,
        "base_sha": result.base_sha,
        "head_sha": result.head_sha,
        "diff_stat": result.diff_stat,
        "detail": result.detail,
        "approval_id": result.approval_id,
        "last_committed_task_id": result.last_committed_task_id,
        "tasks": [
            {
                "id": task.id,
                "sequence": task.sequence,
                "goal": task.goal,
                "status": task.status,
                "attempts": len(task.attempts),
                "verifier_verdict": task.verifier_verdict,
            }
            for task in result.tasks
        ],
    }
    if include_diff:
        payload["diff"] = result.diff
    return payload


def _print_result(
    result: CodingRunResult,
    *,
    json_output: bool,
    include_diff: bool = False,
    color_mode: ColorMode = "plain",
) -> None:
    if json_output:
        typer.echo(json.dumps(_result_payload(result, include_diff=include_diff), sort_keys=True))
        return
    lines = [
        render_metadata(f"run_id: {result.run_id}", mode=color_mode),
        render_status(result.status, mode=color_mode, prefix="status"),
    ]
    if result.branch:
        lines.append(render_metadata(f"branch: {result.branch}", mode=color_mode))
    if result.base_sha:
        lines.append(render_metadata(f"base_sha: {result.base_sha}", mode=color_mode))
    if result.head_sha:
        lines.append(render_metadata(f"head_sha: {result.head_sha}", mode=color_mode))
    if result.diff_stat:
        lines.append(render_metadata(f"diff_stat: {result.diff_stat}", mode=color_mode))
    if result.approval_id:
        lines.append(render_metadata(f"approval_id: {result.approval_id}", mode=color_mode))
    if result.detail:
        lines.append(render_metadata(f"detail: {result.detail}", mode=color_mode))
    typer.echo("\n".join(lines))


def _load_edits(path: Path, *, json_output: bool, color_mode: ColorMode = "plain") -> tuple[SymbolEdit, ...]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _fail(
            "config_invalid",
            f"cannot read --edits {path}: {exc}",
            json_output=json_output,
            color_mode=color_mode,
        )
        raise AssertionError("unreachable") from exc
    if isinstance(raw, Mapping) and "edits" in raw:
        raw = raw["edits"]
    if not isinstance(raw, list) or not raw:
        _fail(
            "config_invalid",
            "--edits must be a non-empty JSON list",
            json_output=json_output,
            color_mode=color_mode,
        )
    edits: list[SymbolEdit] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            _fail(
                "config_invalid",
                f"--edits[{index}] must be an object",
                json_output=json_output,
                color_mode=color_mode,
            )
        anchor = item.get("anchor")
        if not isinstance(anchor, Mapping):
            _fail(
                "config_invalid",
                f"--edits[{index}] needs an anchor object",
                json_output=json_output,
                color_mode=color_mode,
            )
        try:
            parsed_anchor = SymbolAnchor(**dict(anchor))
        except TypeError as exc:
            _fail(
                "config_invalid",
                f"--edits[{index}] anchor is malformed: {exc}",
                json_output=json_output,
                color_mode=color_mode,
            )
        op = item.get("op")
        new_text = item.get("new_text", "")
        rationale = item.get("rationale", "")
        if not isinstance(op, str) or not isinstance(new_text, str) or not isinstance(rationale, str):
            _fail(
                "config_invalid",
                f"--edits[{index}] op, new_text and rationale must be strings",
                json_output=json_output,
                color_mode=color_mode,
            )
        edits.append(SymbolEdit(anchor=parsed_anchor, op=op, new_text=new_text, rationale=rationale))  # type: ignore[arg-type]
    return tuple(edits)


app = build_app()
