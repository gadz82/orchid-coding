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
import json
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
from ..run.pause import CodingApprovalDecision
from ..run.session import CodingRunResult
from ..run.task import CodingTaskSpec
from ..store.sqlite import OrchidSQLiteCodingStore
from ..symbols.repo_map import RepoMapBuilder

__all__ = ["app", "build_app"]

FacadeFactory = Callable[[str | None, Path | None], Any]
ReplFactory = Callable[..., Any]


def _load_cli_config(config: str | None, repository: Path | None) -> LoadedCodingConfig:
    return load_coding_config(config, repository=repository)


def _default_facade(config: str | None, repository: Path | None) -> OrchidCodingAgent:
    return OrchidCodingAgent.from_config_path(config, repository=repository)


def _default_repl(workspace: Path, config_path: str | None = None) -> Any:
    from .repl import CodingRepl

    return CodingRepl(workspace, config_path=config_path)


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
    quota: Callable[[LoadedCodingConfig, str], list[dict[str, Any]]] = _quota_rows
    host_tools: Callable[[LoadedCodingConfig], list[dict[str, Any]]] = _host_tool_rows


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
        help="Sandboxed coding runs: execute, inspect, approve and report.",
        no_args_is_help=False,
    )
    host_tools_app = typer.Typer(name="host-tools", help="Inspect declared host tools.")
    app.add_typer(host_tools_app, name="host-tools")
    memory_app = typer.Typer(name="memory", help="Inspect and decide promoted memory proposals.")
    app.add_typer(memory_app, name="memory")

    def launch_repl(workspace: Path | None, config: str | None = None) -> None:
        target = Path(workspace).expanduser() if workspace is not None else Path.cwd()
        code = 0
        try:
            repl = start_repl(target) if config is None else start_repl(target, config_path=config)
            code = repl.run()
        except typer.Exit:
            raise
        except Exception as exc:  # noqa: BLE001 - the CLI boundary maps every error to an exit code
            code = getattr(exc, "code", None)
            if not isinstance(code, str) or not code:
                code = "internal_error"
            _fail(code, str(exc) or type(exc).__name__, json_output=False)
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
    ) -> None:
        """Start the interactive session when no subcommand is given."""

        if ctx.invoked_subcommand is None:
            launch_repl(workspace, config)

    @app.command("interactive")
    def interactive_command(
        workspace: Annotated[
            Path | None, typer.Option("--workspace", "-w", help="Start the session on this directory.")
        ] = None,
        config: Annotated[
            str | None,
            typer.Option("--config", help="Path to the coding/agents YAML; omit to resolve layers."),
        ] = None,
    ) -> None:
        """Start the interactive session explicitly."""

        launch_repl(workspace, config)

    @app.command("run")
    def run_command(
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
    ) -> None:
        """Start a coding run, or submit it asynchronously."""

        effective_goal = _goal_from_options(goal, task_file, json_output=json_output)
        spec = _spec_from_options(effective_goal, accept or (), target or (), constraint or (), json_output=json_output)

        async def action(coder: Any) -> None:
            if async_submit:
                run_id = await coder.submit(spec)
                if json_output:
                    typer.echo(json.dumps({"run_id": run_id, "status": "submitted"}, sort_keys=True))
                else:
                    typer.echo(run_id)
                return
            result = await coder.run(spec)
            _print_result(result, json_output=json_output)
            code = _result_exit_code(result)
            if code:
                raise typer.Exit(code=code)

        _execute(factory, config, repository, action, json_output=json_output)

    @app.command("status")
    def status_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id.")],
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
    ) -> None:
        """Print the durable run status."""

        async def action(coder: Any) -> None:
            result = await coder.status(run_id)
            _print_result(result, json_output=json_output)

        _execute(factory, config, None, action, json_output=json_output)

    @app.command("show")
    def show_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id.")],
        diff: Annotated[bool, typer.Option("--diff", help="Print the accumulated diff.")] = False,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
    ) -> None:
        """Show a run, optionally with its diff."""

        async def action(coder: Any) -> None:
            result = await coder.status(run_id)
            _print_result(result, json_output=json_output, include_diff=diff)
            if diff and not json_output:
                typer.echo(result.diff or "(no diff)")

        _execute(factory, config, None, action, json_output=json_output)

    @app.command("approve")
    def approve_command(
        run_id: Annotated[str, typer.Argument(help="The paused coding run id.")],
        decision: Annotated[str, typer.Option("--decision", help="approve or edit.")] = "approve",
        edits: Annotated[Path | None, typer.Option("--edits", help="JSON file with pre-formed SymbolEdits.")] = None,
        remember: Annotated[bool, typer.Option("--remember", help="Suppress later requests of the same kind.")] = False,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
    ) -> None:
        """Approve a pending request, or apply corrected edits."""

        chosen = decision.strip().lower()
        if chosen not in {"approve", "edit"}:
            _fail("config_invalid", "--decision must be 'approve' or 'edit'", json_output=json_output)
        if chosen == "edit":
            if edits is None:
                _fail("config_invalid", "--decision edit needs --edits FILE", json_output=json_output)
            corrected = _load_edits(edits, json_output=json_output)
        else:
            if edits is not None:
                _fail("config_invalid", "only --decision edit accepts --edits", json_output=json_output)
            corrected = ()
        approval = CodingApprovalDecision(decision=chosen, edits=corrected, remember=remember)  # type: ignore[arg-type]

        async def action(coder: Any) -> None:
            result = await coder.resume(run_id, approval)
            _print_result(result, json_output=json_output)
            code = _result_exit_code(result)
            if code:
                raise typer.Exit(code=code)

        _execute(factory, config, None, action, json_output=json_output)

    @app.command("reject")
    def reject_command(
        run_id: Annotated[str, typer.Argument(help="The paused coding run id.")],
        feedback: Annotated[str, typer.Option("--feedback", help="What the next attempt must change.")],
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
    ) -> None:
        """Reject a pending request with feedback for the next attempt."""

        approval = CodingApprovalDecision(decision="reject", feedback=feedback)

        async def action(coder: Any) -> None:
            result = await coder.resume(run_id, approval)
            _print_result(result, json_output=json_output)
            code = _result_exit_code(result)
            if code:
                raise typer.Exit(code=code)

        _execute(factory, config, None, action, json_output=json_output)

    @app.command("abort")
    def abort_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id.")],
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
    ) -> None:
        """Cancel a run; the branch and its commits are kept."""

        async def action(coder: Any) -> None:
            await coder.abort(run_id)
            if json_output:
                typer.echo(json.dumps({"run_id": run_id, "status": "aborted"}, sort_keys=True))
            else:
                typer.echo(f"aborted: {run_id}")

        _execute(factory, config, None, action, json_output=json_output)

    @app.command("feedback")
    def feedback_command(
        run_id: Annotated[str, typer.Argument(help="The active coding run id.")],
        message: Annotated[str, typer.Argument(help="Typed steering for the active task.")],
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        idempotency_key: Annotated[
            str | None,
            typer.Option("--idempotency-key", help="Repeating the same key delivers the feedback once."),
        ] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
    ) -> None:
        """Send typed feedback to the active task without starting a new run."""

        async def action(coder: Any) -> None:
            if idempotency_key is None:
                await coder.send_feedback(run_id, message)
            else:
                await coder.send_feedback(run_id, message, idempotency_key=idempotency_key)
            if json_output:
                typer.echo(json.dumps({"run_id": run_id, "status": "feedback_sent"}, sort_keys=True))
            else:
                typer.echo(f"feedback sent: {run_id}")

        _execute(factory, config, None, action, json_output=json_output)

    @app.command("report")
    def report_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id.")],
        output: Annotated[str, typer.Option("--output", help="md or json.")] = "md",
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
    ) -> None:
        """Render the run report for review."""

        chosen = output.strip().lower()
        if chosen not in {"md", "json"}:
            _fail("config_invalid", "--output must be 'md' or 'json'", json_output=False)
        json_output = chosen == "json"

        async def action(coder: Any) -> None:
            report = await coder.report(run_id)
            if json_output:
                typer.echo(report.to_json())
            else:
                typer.echo(report.markdown)

        _execute(factory, config, None, action, json_output=json_output)

    @app.command("map")
    def map_command(
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        budget: Annotated[int | None, typer.Option("--budget", help="Token budget for the rendered map.")] = None,
    ) -> None:
        """Print the repository map (signatures only)."""

        loaded = _surface(lambda: read_only.load_config(config, None))
        if budget is not None and budget <= 0:
            _fail("config_invalid", "--budget must be positive", json_output=False)
        typer.echo(_surface(lambda: read_only.repo_map(loaded, budget)))

    @app.command("quota")
    def quota_command(
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        window: Annotated[str, typer.Option("--window", help="5h, week or month.")] = "5h",
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
    ) -> None:
        """Print token utilisation for one window."""

        chosen = window.strip().lower()
        if chosen not in {"5h", "week", "month"}:
            _fail("config_invalid", "--window must be '5h', 'week' or 'month'", json_output=json_output)
        loaded = _surface(lambda: read_only.load_config(config, None), json_output=json_output)
        rows = _surface(lambda: read_only.quota(loaded, chosen), json_output=json_output)
        if json_output:
            typer.echo(json.dumps(rows, sort_keys=True))
            return
        if not rows:
            typer.echo(f"no quota usage recorded for window {chosen}")
            return
        for row in rows:
            limit = row.get("limit")
            remaining = row.get("remaining")
            typer.echo(
                f"{row.get('model')} {row.get('role')} {row.get('window')} "
                f"used={row.get('used_tokens')} limit={limit if limit is not None else 'unbounded'} "
                f"remaining={remaining if remaining is not None else 'unbounded'} "
                f"calls={row.get('calls')} estimated={row.get('estimated')}"
            )

    @memory_app.command("list")
    def memory_list_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id whose tenant memory is listed.")],
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
    ) -> None:
        """List memory rows visible to the run tenant."""

        async def action(coder: Any) -> None:
            items = await coder.proposals(run_id)
            rows = [_memory_payload(item) for item in items]
            if json_output:
                typer.echo(json.dumps(rows, sort_keys=True))
                return
            if not rows:
                typer.echo("no memory rows")
                return
            for row in rows:
                typer.echo(
                    f"{row.get('id')} [{row.get('status')}] scope={row.get('scope')} "
                    f"tenant={row.get('tenant_key')} {row.get('statement')}"
                )

        _execute(factory, config, None, action, json_output=json_output)

    @memory_app.command("approve")
    def memory_approve_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id.")],
        memory_id: Annotated[str, typer.Argument(help="The memory row id.")],
        feedback: Annotated[str | None, typer.Option("--feedback", help="Optional decision note.")] = None,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
    ) -> None:
        """Approve one proposed or conflicted memory row."""

        async def action(coder: Any) -> None:
            item = await coder.decide_memory(run_id, memory_id, approve=True, feedback=feedback)
            _print_memory(item, json_output=json_output)

        _execute(factory, config, None, action, json_output=json_output)

    @memory_app.command("reject")
    def memory_reject_command(
        run_id: Annotated[str, typer.Argument(help="The coding run id.")],
        memory_id: Annotated[str, typer.Argument(help="The memory row id.")],
        feedback: Annotated[str | None, typer.Option("--feedback", help="Optional decision note.")] = None,
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
    ) -> None:
        """Reject one proposed or conflicted memory row."""

        async def action(coder: Any) -> None:
            item = await coder.decide_memory(run_id, memory_id, approve=False, feedback=feedback)
            _print_memory(item, json_output=json_output)

        _execute(factory, config, None, action, json_output=json_output)

    @host_tools_app.command("list")
    def host_tools_list_command(
        config: Annotated[str | None, typer.Option("--config", help="Path to the coding/agents YAML.")] = None,
        json_output: Annotated[bool, typer.Option("--json", help="Print plain JSON.")] = False,
    ) -> None:
        """List the declared host tools and their hash status."""

        loaded = _surface(lambda: read_only.load_config(config, None), json_output=json_output)
        rows = _surface(lambda: read_only.host_tools(loaded), json_output=json_output)
        if json_output:
            typer.echo(json.dumps(rows, sort_keys=True))
            return
        if not rows:
            typer.echo("no host tools declared")
            return
        for row in rows:
            state = "ready" if row.get("ready") else f"disabled ({row.get('code')}: {row.get('detail')})"
            typer.echo(f"{row.get('name')}: {state} sha256={str(row.get('sha256'))[:12]}")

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


def _print_memory(item: Any, *, json_output: bool) -> None:
    row = _memory_payload(item)
    if json_output:
        typer.echo(json.dumps(row, sort_keys=True))
        return
    typer.echo(f"{row.get('id')} [{row.get('status')}] scope={row.get('scope')} {row.get('statement')}")


def _goal_from_options(goal: str | None, task_file: Path | None, *, json_output: bool) -> str:
    text = goal
    if task_file is not None:
        try:
            file_text = task_file.read_text(encoding="utf-8")
        except OSError as exc:
            _fail("config_invalid", f"cannot read --task-file {task_file}: {exc}", json_output=json_output)
        if not text or not text.strip():
            text = file_text
    if not text or not text.strip():
        _fail("config_invalid", "run needs --goal or a non-empty --task-file", json_output=json_output)
    return text


def _spec_from_options(
    goal: str,
    accept: Sequence[str],
    target: Sequence[str],
    constraint: Sequence[str],
    *,
    json_output: bool,
) -> CodingTaskSpec:
    try:
        return CodingTaskSpec(
            goal=goal,
            acceptance=tuple(accept),
            target_paths=tuple(target),
            constraints=tuple(constraint),
        )
    except ValueError as exc:
        _fail("config_invalid", str(exc), json_output=json_output)
        raise AssertionError("unreachable") from exc


def _execute(
    factory: FacadeFactory,
    config: str | None,
    repository: Path | None,
    action: Callable[[Any], Any],
    *,
    json_output: bool,
) -> Any:
    try:
        facade = factory(config, repository)
        return asyncio.run(_with_facade(facade, action))
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001 - the CLI boundary maps every error to an exit code
        code = getattr(exc, "code", None)
        if not isinstance(code, str) or not code:
            code = "internal_error"
        _fail(code, str(exc) or type(exc).__name__, json_output=json_output)


async def _with_facade(facade: Any, action: Callable[[Any], Any]) -> Any:
    async with facade as coder:
        return await action(coder)


def _surface(action: Callable[[], Any], *, json_output: bool = False) -> Any:
    try:
        return action()
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001 - a read-only surface has the same exit contract
        code = getattr(exc, "code", None)
        if not isinstance(code, str) or not code:
            code = "internal_error"
        _fail(code, str(exc) or type(exc).__name__, json_output=json_output)


def _fail(code: str, message: str, *, json_output: bool) -> None:
    if json_output:
        typer.echo(json.dumps({"error": code, "message": message}, sort_keys=True), err=True)
    else:
        typer.echo(f"{code}: {message}", err=True)
    raise typer.Exit(code=exit_code_for(code))


def _result_exit_code(result: CodingRunResult) -> int:
    # A deadline is reported as an aborted run by the session. A paused run can
    # mention a path containing "deadline"; it is resumable and exits 0.
    detail = (result.detail or "").lower()
    if result.status == "aborted" and "deadline" in detail:
        return 4
    if result.status in {"failed", "partial"}:
        return 3
    return 0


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
) -> None:
    if json_output:
        typer.echo(json.dumps(_result_payload(result, include_diff=include_diff), sort_keys=True))
        return
    lines = [f"run_id: {result.run_id}", f"status: {result.status}"]
    if result.branch:
        lines.append(f"branch: {result.branch}")
    if result.base_sha:
        lines.append(f"base_sha: {result.base_sha}")
    if result.head_sha:
        lines.append(f"head_sha: {result.head_sha}")
    if result.diff_stat:
        lines.append(f"diff_stat: {result.diff_stat}")
    if result.approval_id:
        lines.append(f"approval_id: {result.approval_id}")
    if result.detail:
        lines.append(f"detail: {result.detail}")
    typer.echo("\n".join(lines))


def _load_edits(path: Path, *, json_output: bool) -> tuple[SymbolEdit, ...]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _fail("config_invalid", f"cannot read --edits {path}: {exc}", json_output=json_output)
        raise AssertionError("unreachable") from exc
    if isinstance(raw, Mapping) and "edits" in raw:
        raw = raw["edits"]
    if not isinstance(raw, list) or not raw:
        _fail("config_invalid", "--edits must be a non-empty JSON list", json_output=json_output)
    edits: list[SymbolEdit] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            _fail("config_invalid", f"--edits[{index}] must be an object", json_output=json_output)
        anchor = item.get("anchor")
        if not isinstance(anchor, Mapping):
            _fail("config_invalid", f"--edits[{index}] needs an anchor object", json_output=json_output)
        try:
            parsed_anchor = SymbolAnchor(**dict(anchor))
        except TypeError as exc:
            _fail("config_invalid", f"--edits[{index}] anchor is malformed: {exc}", json_output=json_output)
        op = item.get("op")
        new_text = item.get("new_text", "")
        rationale = item.get("rationale", "")
        if not isinstance(op, str) or not isinstance(new_text, str) or not isinstance(rationale, str):
            _fail(
                "config_invalid",
                f"--edits[{index}] op, new_text and rationale must be strings",
                json_output=json_output,
            )
        edits.append(SymbolEdit(anchor=parsed_anchor, op=op, new_text=new_text, rationale=rationale))  # type: ignore[arg-type]
    return tuple(edits)


app = build_app()
