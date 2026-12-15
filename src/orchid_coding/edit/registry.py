"""Extension to edit-backend resolution and the v1 registration seam.

``.py``, ``.pyi`` and ``.pyw`` resolve to the standard-library Python backend
because they use Python syntax. Every other single extension resolves to the
universal text backend. Files with no extension and binary prefixes are refused
before a backend is chosen.

Backend modules are imported inside their factories, so a missing optional
backend cannot break the package import and a failing factory becomes a typed
edit error. ``unsupported_file_type`` and ``unsupported_encoding`` are
backend-level codes outside the IR's applier-owned code literal: the registry
and the text backend raise them before an edit is attempted.
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Callable
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Final

from .ir import INVALID_EDIT, EditError

if TYPE_CHECKING:
    from .applier import EditBackend

    BackendFactory = Callable[[], EditBackend] | EditBackend
else:
    BackendFactory = object

__all__ = [
    "UNSUPPORTED_ENCODING",
    "UNSUPPORTED_FILE_TYPE",
    "backend_for",
    "backend_selector",
    "register_backend",
    "registered_extensions",
    "unregister_backend",
]

UNSUPPORTED_FILE_TYPE: Final = "unsupported_file_type"
UNSUPPORTED_ENCODING: Final = "unsupported_encoding"

# These are backend-level codes outside the IR's applier-owned EditErrorCode literal:
# the registry and the text backend refuse a file before an edit reaches the applier.

_BINARY_PROBE_BYTES: Final = 8192


def _python_backend() -> EditBackend:
    from .python_editor import PythonEditor

    return PythonEditor()


def _text_backend() -> EditBackend:
    from .text_editor import TextEditor

    return TextEditor()


_TREE_SITTER_EXTENSIONS: Final = (
    ".go",
    ".js",
    ".mjs",
    ".cjs",
    ".jsx",
    ".ts",
    ".mts",
    ".cts",
    ".tsx",
    ".rs",
)


def _tree_sitter_backend(extension: str) -> BackendFactory:
    def factory() -> EditBackend:
        try:
            module = importlib.import_module("orchid_coding.edit.tree_sitter_editor")
            return module.tree_sitter_editor_for(extension)
        except (ImportError, AttributeError, LookupError):
            # The extra or one grammar is absent: keep the text fallback and
            # let the result name the weaker resolver.
            from .text_editor import TextEditor

            return TextEditor()

    return factory


_PYTHON_EXTENSIONS: Final = (".py", ".pyi", ".pyw")
_BUILTINS: Final[dict[str, BackendFactory]] = {extension: _python_backend for extension in _PYTHON_EXTENSIONS}
_BUILTINS.update({extension: _tree_sitter_backend(extension) for extension in _TREE_SITTER_EXTENSIONS})
_CUSTOM: dict[str, BackendFactory] = {}


def backend_for(
    path: str | os.PathLike[str],
    *,
    head: bytes | None = None,
) -> EditBackend:
    """Return the backend for a path, or raise ``unsupported_file_type``.

    ``head`` is an optional bounded prefix of the file: a NUL byte there refuses
    the path as binary before a caller reads the rest of a large file.
    """

    label = os.fspath(path)
    extension = _extension(label)
    if not extension:
        raise EditError(
            UNSUPPORTED_FILE_TYPE,
            f"{label} has no file extension; the edit registry cannot choose a backend",
        )
    if head is not None and b"\x00" in head[:_BINARY_PROBE_BYTES]:
        raise EditError(
            UNSUPPORTED_FILE_TYPE,
            f"{label} looks binary (NUL byte in the first {len(head[:_BINARY_PROBE_BYTES])} bytes); "
            "refusing to edit it as text",
        )
    factory = _CUSTOM.get(extension)
    if factory is None:
        factory = _BUILTINS.get(extension)
    if factory is None:
        factory = _text_backend
    return _instantiate(extension, factory)


def backend_selector(root: str | os.PathLike[str]) -> Callable[[str], EditBackend]:
    """Return an ``EditApplier`` selector that probes each file before selection.

    The applier passes only a repository-relative path, so this selector reads a
    bounded prefix from the worktree and can refuse a binary file before the
    applier reads the whole file. A path that resolves through a symlink is not
    probed; the applier refuses it before writing.
    """

    base = Path(root).expanduser().resolve(strict=True)

    def select(relative: str) -> EditBackend:
        return backend_for(relative, head=_probe_head(base, relative))

    return select


def register_backend(extension: str, backend: BackendFactory, *, replace: bool = False) -> None:
    """Register a backend factory or instance for one extension.

    Factories are called per selection, so a stateful backend must be registered
    as an instance. A built-in extension can only be replaced explicitly.
    """

    suffix = _normalize_extension(extension)
    if not callable(backend) and not _is_backend(backend):
        raise TypeError("backend must be a zero-argument callable, a backend class or a backend instance")
    if not replace and (suffix in _BUILTINS or suffix in _CUSTOM):
        raise ValueError(f"a backend is already registered for {suffix!r}; pass replace=True")
    _CUSTOM[suffix] = backend


def unregister_backend(extension: str) -> bool:
    """Remove a custom registration; built-in extensions are not removable."""

    return _CUSTOM.pop(_normalize_extension(extension), None) is not None


def registered_extensions() -> tuple[str, ...]:
    """Return the extensions with an explicit backend, built-ins included."""

    return tuple(sorted({*_BUILTINS, *_CUSTOM}))


def _probe_head(base: Path, relative: str) -> bytes | None:
    lexical = base / relative
    try:
        resolved = lexical.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None
    if resolved != lexical or not resolved.is_relative_to(base):
        return None
    if not resolved.is_file():
        return None
    try:
        with open(resolved, "rb") as handle:
            return handle.read(_BINARY_PROBE_BYTES)
    except (OSError, ValueError):
        return None


def _instantiate(extension: str, factory: BackendFactory) -> EditBackend:
    try:
        if isinstance(factory, type):
            backend = factory()
        elif _is_backend(factory):
            backend = factory
        elif callable(factory):
            backend = factory()
        else:
            raise TypeError("the registration is neither a factory nor a backend")
    except Exception as exc:
        raise EditError(
            INVALID_EDIT,
            f"cannot load the backend registered for {extension!r}: {type(exc).__name__}: {exc}",
        ) from exc
    if not _is_backend(backend):
        raise EditError(
            INVALID_EDIT,
            f"the backend registered for {extension!r} does not implement anchor_text, apply and validate",
        )
    return backend


def _is_backend(value: object) -> bool:
    name = getattr(value, "name", None)
    return isinstance(name, str) and all(
        callable(getattr(value, attribute, None)) for attribute in ("anchor_text", "apply", "validate")
    )


def _extension(path: str) -> str:
    return PurePath(path).suffix.lower()


def _normalize_extension(extension: str) -> str:
    if not isinstance(extension, str) or not extension:
        raise ValueError("extension must be a non-empty string such as '.py'")
    suffix = extension.lower()
    if not suffix.startswith(".") or len(suffix) == 1:
        raise ValueError(f"extension {extension!r} must be a file suffix such as '.py'")
    if "." in suffix[1:] or "/" in suffix or "\\" in suffix:
        raise ValueError(f"extension {extension!r} must be one suffix without separators or extra dots")
    return suffix
