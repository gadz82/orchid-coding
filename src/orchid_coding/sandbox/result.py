"""The value a sandbox command returns, and the per-stream output cap.

A verifier command can emit any amount of text. The capture keeps the head and
the tail of each stream and elides the middle, so a failing test still shows its
first error and its final summary without unbounded memory or unbounded report
size. The elision marker counts toward the configured cap.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["OrchidSandboxResult", "StreamCapture"]

_MARKER_ALLOWANCE = 64
_FALLBACK_MARKER = b"\n... [output elided] ...\n"


def _decode(data: bytes) -> str:
    # A cap can split a multi-byte character; replacement is better than losing the stream.
    return data.decode("utf-8", errors="replace")


@dataclass(frozen=True, slots=True)
class OrchidSandboxResult:
    """What one command produced, including why it stopped."""

    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    truncated: bool = False


class StreamCapture:
    """Collects one byte stream while retaining at most ``max_bytes``.

    Memory stays bounded while the command runs: only the head and the tail are
    kept. ``render`` returns the elided text and whether anything was dropped.
    """

    def __init__(self, max_bytes: int) -> None:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        self._limit = max_bytes
        self._head_limit = max_bytes // 2
        self._tail_limit = max_bytes - self._head_limit
        self._head = bytearray()
        self._tail = bytearray()
        self.total_bytes = 0

    def feed(self, chunk: bytes) -> None:
        """Add one chunk without retaining more than the configured limit."""

        if not chunk:
            return
        self.total_bytes += len(chunk)
        room = self._head_limit - len(self._head)
        if room > 0:
            take = min(room, len(chunk))
            self._head += chunk[:take]
            chunk = chunk[take:]
        if chunk and self._tail_limit:
            self._tail += chunk
            excess = len(self._tail) - self._tail_limit
            if excess > 0:
                del self._tail[:excess]

    def render(self) -> tuple[str, bool]:
        """Return the decoded capture and whether the middle was elided."""

        if self.total_bytes <= self._limit:
            return _decode(bytes(self._head) + bytes(self._tail)), False
        if self._limit <= _MARKER_ALLOWANCE:
            # A cap smaller than the marker cannot show both ends and a marker; keep the head.
            return _decode(bytes(self._head[: self._limit])), True
        keep = self._limit - _MARKER_ALLOWANCE
        head = bytes(self._head[: keep // 2])
        tail_budget = keep - len(head)
        tail = bytes(self._tail[-tail_budget:]) if tail_budget else b""
        elided = self.total_bytes - len(head) - len(tail)
        marker = f"\n... [{elided} bytes elided] ...\n".encode()
        if len(marker) > _MARKER_ALLOWANCE:
            marker = _FALLBACK_MARKER
        return _decode(head + marker + tail), True
