"""Coding-run MCP stdio manager: declared servers inside the sandbox with audit."""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchid_ai import OrchidAuthContext
from orchid_ai.mcp import MCPStdioClient, MCPStdioRefusedError

from ..config.schema import McpServerConfig
from ..sandbox.base import OrchidSandbox
from ..store.base import HostToolInvocation, OrchidCodingStore

__all__ = ["CodingMcpManager"]

_DOCKER_ENV_KEYS = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "HOME",
    "PATH",
    "XDG_RUNTIME_DIR",
    "SSH_AUTH_SOCK",
)


# ORCHID-MEM: 01a2787a-de27-761c-8879-90efab6b93d4 — Coding MCP manager: declared stdio servers launched in the sandbox with strict env and launch audit.
class CodingMcpManager:
    """Start only declared stdio servers inside a coding sandbox and record the launch."""

    def __init__(
        self,
        servers: Sequence[McpServerConfig],
        *,
        run_id: str,
        sandbox: OrchidSandbox,
        store: OrchidCodingStore,
        workspace_root: str | Path,
        clock: Callable[[], datetime] | None = None,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._servers = {server.name: server for server in servers}
        self._run_id = run_id
        self._sandbox = sandbox
        self._store = store
        self._workspace_root = str(workspace_root)
        self._clock = clock
        self._client_factory = client_factory

    def _now(self) -> datetime:
        if self._clock is None:
            return datetime.now(UTC)
        if callable(self._clock):
            return self._clock()
        return self._clock.now()

    @property
    def declared_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._servers))

    def declared(self, name: str) -> McpServerConfig:
        server = self._servers.get(name)
        if server is None:
            raise MCPStdioRefusedError(
                f"stdio MCP server {name!r} is not declared in coding.mcp_servers; "
                "declare the executable explicitly before using it"
            )
        if not server.allow_stdio:
            raise MCPStdioRefusedError(
                f"stdio MCP server {name!r} requires allow_stdio=true; "
                "declare the executable explicitly before using it"
            )
        return server

    async def start(self, name: str) -> Any:
        """Start and initialize the declared server, then record its launch audit row."""

        server = self.declared(name)
        await self._sandbox.start()
        argv = self._sandbox.stdio_command(server.command, server.env)
        host_env = {key: os.environ[key] for key in _DOCKER_ENV_KEYS if key in os.environ}
        factory = self._client_factory or MCPStdioClient
        client = factory(
            argv,
            {},
            allow_stdio=True,
            server_name=server.name,
            host_env=host_env,
        )
        warm_cache = getattr(client, "warm_cache", None)
        if not callable(warm_cache):
            raise TypeError("the MCP client factory returned a client without warm_cache()")
        await warm_cache(
            OrchidAuthContext(access_token="coding-mcp", tenant_key="coding"),
        )
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        await self._store.record_host_tool_invocation(
            HostToolInvocation(
                id=uuid.uuid4().hex,
                run_id=self._run_id,
                tool=f"mcp:{server.name}",
                argv=tuple(server.command),
                cwd=self._workspace_root,
                invoked_at=now.astimezone(UTC).isoformat(),
                approver="declared",
            )
        )
        return client
