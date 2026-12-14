"""Apply one symbol edit to a worktree, atomically and inside its scope.

The applier is the only writer: it checks the target globs, refuses an
out-of-scope path or a disallowed delete, verifies the stale hash, asks the
backend for the new text, writes a sibling temp file, validates what landed on
disk and replaces the original. A failure leaves the original bytes untouched
and never leaves a temp file behind.
"""

from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath
from typing import Protocol

# The shared matcher is stdlib-only. Importing it also runs config/__init__, which pulls the
# Pydantic schema; the applier itself uses no Pydantic model and must not.
from ..config.globs import compile_pattern, matches
from .ir import (
    ANCHOR_NOT_FOUND,
    DELETE_NOT_ALLOWED,
    INVALID_EDIT,
    OUT_OF_SCOPE_PATH,
    STALE_ANCHOR,
    EditError,
    EditResult,
    SymbolEdit,
    sha256_bytes,
    sha256_text,
)

__all__ = ["EditApplier", "EditBackend"]

_DEFAULT_INCLUDE = ("**/*",)


class EditBackend(Protocol):
    """What the applier needs from a language backend."""

    name: str

    def anchor_text(self, source: str, edit: SymbolEdit, file: str) -> str: ...

    def apply(self, source: str, edit: SymbolEdit, file: str) -> str: ...

    def validate(self, source: str, file: str) -> None: ...


# ORCHID-MEM: 01a26995-fd74-71db-87e0-dd584286749b — Applies symbol edits atomically under the target scope and content hash.
class EditApplier:
    """Apply symbol-edited text under a configured include/exclude scope."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        include: Sequence[str] = _DEFAULT_INCLUDE,
        exclude: Sequence[str] = (),
        allow_delete: bool = False,
        backend: EditBackend | None = None,
        backend_selector: Callable[[str], EditBackend] | None = None,
    ) -> None:
        self._root = Path(root).expanduser().resolve(strict=True)
        if not self._root.is_dir():
            raise ValueError(f"worktree root {self._root} is not a directory")
        if backend is not None and backend_selector is not None:
            raise ValueError("pass backend or backend_selector, not both")
        if isinstance(include, str) or isinstance(exclude, str):
            raise TypeError("include and exclude must be sequences of glob patterns, not a bare string")
        for pattern in (*include, *exclude):
            # Fail at construction, not on the first edit, when a configured glob is unusable.
            compile_pattern(pattern)
        self._include = tuple(include)
        self._exclude = tuple(exclude)
        self._allow_delete = allow_delete
        self._backend = backend
        self._backend_selector = backend_selector

    def apply(self, edit: SymbolEdit) -> EditResult:
        """Apply ``edit`` and return a model-facing result; never raise an edit error."""

        anchor = edit.anchor
        relative = anchor.file
        resolved_by = ""
        backend: EditBackend | None = None
        try:
            relative = self._relative_path(anchor.file)
            self._require_scope(relative)
            backend = self._select_backend(relative)
            path = self._target_path(relative)
            resolved_by = backend.name
            if edit.op == "delete" and not self._allow_delete:
                raise EditError(
                    DELETE_NOT_ALLOWED,
                    f"{relative} was not deleted: target.allow_delete is false",
                )
            raw = self._read(path, relative)
            try:
                source = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise EditError(
                    INVALID_EDIT,
                    f"{relative} is not valid UTF-8 (byte {exc.start}); refusing to edit it as text",
                ) from exc

            anchor_text = self._call_backend(
                backend,
                "resolve",
                relative,
                backend.anchor_text,
                source,
                edit,
                relative,
            )
            expected = anchor.content_hash.strip().lower()
            if expected and sha256_text(anchor_text) != expected:
                raise EditError(
                    STALE_ANCHOR,
                    f"the anchor for {anchor.symbol or '<module>'} in {relative} changed after it was read; "
                    "re-read the file and emit a fresh hash",
                )

            new_source = self._call_backend(
                backend,
                "apply",
                relative,
                backend.apply,
                source,
                edit,
                relative,
            )
            new_bytes = new_source.encode("utf-8")
            before_sha = sha256_bytes(raw)
            after_sha = sha256_bytes(new_bytes)
            self._write_atomic(path, relative, new_bytes, backend)
            resolved_by = getattr(backend, "resolved_by", backend.name) or backend.name
        except EditError as exc:
            if backend is not None:
                resolved_by = getattr(backend, "resolved_by", resolved_by) or resolved_by
            return EditResult(
                ok=False,
                file=relative,
                symbol=anchor.symbol,
                resolved_by=resolved_by,
                error_code=exc.code,
                error_detail=exc.detail,
                error_line=exc.line,
                error_column=exc.column,
            )

        return EditResult(
            ok=True,
            file=relative,
            symbol=anchor.symbol,
            resolved_by=resolved_by,
            applied_sha=after_sha,
            before_sha=before_sha,
        )

    def _relative_path(self, file: str) -> str:
        if not file or "\x00" in file:
            raise EditError(OUT_OF_SCOPE_PATH, "anchor.file must be a non-empty repository-relative path")
        if "\\" in file:
            raise EditError(OUT_OF_SCOPE_PATH, f"anchor.file {file!r} must use POSIX '/' separators")
        pure = PurePosixPath(file)
        if pure.is_absolute():
            raise EditError(OUT_OF_SCOPE_PATH, f"anchor.file {file!r} must be repository-relative, not absolute")
        if any(part == ".." for part in pure.parts):
            raise EditError(OUT_OF_SCOPE_PATH, f"anchor.file {file!r} must not escape the worktree")
        relative = pure.as_posix()
        if relative in {"", "."}:
            raise EditError(OUT_OF_SCOPE_PATH, f"anchor.file {file!r} does not name a file")
        return relative

    def _target_path(self, relative: str) -> Path:
        lexical = self._root / relative
        try:
            resolved = lexical.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise EditError(OUT_OF_SCOPE_PATH, f"{relative} cannot be resolved inside the worktree: {exc}") from exc
        if resolved != lexical:
            # A symlink in any component would make the bytes written differ from the
            # path the glob scope approved, so no path with a symlink is written through.
            raise EditError(
                OUT_OF_SCOPE_PATH,
                f"{relative} traverses a symlink ({lexical} -> {resolved}); refusing to write through it",
            )
        if lexical == self._root or not lexical.is_relative_to(self._root):
            raise EditError(OUT_OF_SCOPE_PATH, f"{relative} resolves outside the worktree {self._root}")
        return lexical

    def _require_scope(self, relative: str) -> None:
        if not any(matches(relative, pattern) for pattern in self._include):
            rendered = ", ".join(repr(pattern) for pattern in self._include)
            raise EditError(OUT_OF_SCOPE_PATH, f"{relative} is not in target.include ({rendered})")
        excluded = [pattern for pattern in self._exclude if matches(relative, pattern)]
        if excluded:
            rendered = ", ".join(repr(pattern) for pattern in excluded)
            raise EditError(OUT_OF_SCOPE_PATH, f"{relative} is excluded by target.exclude ({rendered})")

    def _backend_for(self, relative: str) -> EditBackend:
        if self._backend_selector is not None:
            return self._backend_selector(relative)
        if self._backend is None:
            from .python_editor import PythonEditor

            self._backend = PythonEditor()
        return self._backend

    def _select_backend(self, relative: str) -> EditBackend:
        try:
            backend = self._backend_for(relative)
        except EditError:
            raise
        except Exception as exc:
            raise EditError(
                INVALID_EDIT,
                f"backend selection failed for {relative}: {type(exc).__name__}: {exc}",
            ) from exc
        if backend is None:
            raise EditError(INVALID_EDIT, f"backend selection returned no backend for {relative}")
        return backend

    def _call_backend(
        self,
        backend: EditBackend,
        action: str,
        relative: str,
        call: Callable[..., str],
        *args: object,
    ) -> str:
        try:
            result = call(*args)
        except EditError:
            raise
        except Exception as exc:
            raise EditError(
                INVALID_EDIT,
                f"backend {backend.name!r} could not {action} {relative}: {type(exc).__name__}: {exc}",
            ) from exc
        if not isinstance(result, str):
            raise EditError(
                INVALID_EDIT,
                f"backend {backend.name!r} returned {type(result).__name__} from {action} {relative}; expected text",
            )
        return result

    def _read(self, path: Path, relative: str) -> bytes:
        if not path.is_file():
            raise EditError(ANCHOR_NOT_FOUND, f"{relative} does not exist as a regular file in the worktree")
        try:
            return path.read_bytes()
        except OSError as exc:
            raise EditError(INVALID_EDIT, f"{relative} could not be read: {exc}") from exc

    def _write_atomic(
        self,
        path: Path,
        relative: str,
        data: bytes,
        backend: EditBackend,
    ) -> None:
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            mode = None

        try:
            descriptor, temp_name = tempfile.mkstemp(
                prefix=f".{path.name}.",
                suffix=".tmp",
                dir=path.parent,
            )
        except OSError as exc:
            raise EditError(INVALID_EDIT, f"{relative} could not be staged for writing: {exc}") from exc

        temporary = Path(temp_name)
        try:
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    staged = temporary.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    raise EditError(INVALID_EDIT, f"staged text for {relative} is unreadable: {exc}") from exc
                try:
                    backend.validate(staged, relative)
                except EditError:
                    raise
                except Exception as exc:
                    raise EditError(
                        INVALID_EDIT,
                        f"backend {backend.name!r} validation failed for {relative}: {type(exc).__name__}: {exc}",
                    ) from exc
                if mode is not None:
                    os.chmod(temporary, mode)
                os.replace(temporary, path)
            except OSError as exc:
                raise EditError(INVALID_EDIT, f"{relative} could not be replaced atomically: {exc}") from exc
        finally:
            # A validation or replace failure must not leave the staged bytes behind.
            if temporary.exists():
                try:
                    temporary.unlink()
                except OSError:
                    pass
