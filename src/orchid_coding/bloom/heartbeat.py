"""Coding-run heartbeat: liveness for duplicate-start refusal and recovery.

A heartbeat is a small row keyed by run id. It is live while it is younger
than twice the configured interval; a stale beat lets a reclaimed lease take
ownership. The monitor writes a beat immediately and then every interval while
the run is in flight, so the queue's missing lease renewal is covered.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from ..store.base import CodingHeartbeat, OrchidCodingStore

__all__ = ["HeartbeatManager"]

logger = logging.getLogger(__name__)


def _clock_now(clock: Any) -> datetime:
    if callable(clock):
        return clock()
    now = getattr(clock, "now", None)
    if callable(now):
        return now()
    raise TypeError("the heartbeat clock must be callable or expose now()")


def _iso(at: datetime) -> str:
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return at.astimezone(UTC).isoformat()


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


class HeartbeatManager:
    """Read, write and own the heartbeat for coding runs."""

    def __init__(
        self,
        store: OrchidCodingStore,
        *,
        heartbeat_seconds: int,
        clock: Any | None = None,
        host: str | None = None,
        pid: int | None = None,
    ) -> None:
        if heartbeat_seconds <= 0:
            raise ValueError("heartbeat_seconds must be positive")
        self._store = store
        self._interval = heartbeat_seconds
        self._clock = clock or (lambda: datetime.now(UTC))
        self._host = host or socket.gethostname()
        self._pid = pid if pid is not None else os.getpid()
        self._last_error: BaseException | None = None

    @property
    def last_error(self) -> BaseException | None:
        """The first monitor write failure, if the heartbeat was lost."""

        return self._last_error

    def record_error(self, error: BaseException) -> None:
        """Record a heartbeat failure without raising into the run result."""

        self._last_error = error
        logger.warning("coding heartbeat lost: %s", error)

    def clear_error(self) -> None:
        self._last_error = None

    @property
    def interval_seconds(self) -> int:
        return self._interval

    @property
    def stale_after_seconds(self) -> int:
        return self._interval * 2

    def is_live(self, heartbeat: CodingHeartbeat | None, *, at: datetime | None = None) -> bool:
        if heartbeat is None:
            return False
        moment = at or _clock_now(self._clock)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        age = moment.astimezone(UTC) - _parse(heartbeat.beat_at)
        return age <= timedelta(seconds=self.stale_after_seconds)

    async def latest(self, run_id: str) -> CodingHeartbeat | None:
        return await self._store.latest_heartbeat(run_id)

    async def beat(self, run_id: str, *, at: datetime | None = None) -> CodingHeartbeat:
        moment = at or _clock_now(self._clock)
        return await self._store.write_heartbeat(
            CodingHeartbeat(
                run_id=run_id,
                beat_at=_iso(moment),
                host=self._host,
                pid=self._pid,
            )
        )

    async def take_ownership(self, run_id: str) -> CodingHeartbeat:
        """Write a fresh beat, claiming a stale or absent run."""

        return await self.beat(run_id)

    @asynccontextmanager
    async def monitor(self, run_id: str):
        """Keep a run's heartbeat fresh for the duration of the block."""

        stop = asyncio.Event()

        self.clear_error()

        async def loop() -> None:
            while not stop.is_set():
                try:
                    await self.beat(run_id)
                except Exception as exc:  # noqa: BLE001 - a lost heartbeat must not replace the run result
                    self.record_error(exc)
                    return
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self._interval)
                except TimeoutError:
                    continue

        task = asyncio.create_task(loop())
        try:
            yield
        finally:
            stop.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
