"""Extension to edit-backend resolution and the v1 registration seam.

``.py`` resolves to the standard-library backend; every other single extension
resolves to the universal text backend. Files with no extension and binary
prefixes are refused before a backend is chosen. Backend modules are imported
inside their factories, so a missing optional backend cannot break the package
import and a failing factory becomes a typed edit error.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import PurePath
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
    "register_backend",
    "registered_extensions",
    "unregister_backend",
]

UNSUPPORTED_FILE_TYPE: Final = "unsupported_file_type"
UNSUPPORTED_ENCODING: Final = "unsupported_encoding"

_BINARY_PROBE_BYTES: Final = 8192


def _python_backend() -> EditBackend:
    from .python_editor import PythonEditor

    return PythonEditor()


def _text_backend() -> EditBackend:
    from .text_editor import TextEditor

    return TextEditor()


_BUILTINS: Final[dict[str, BackendFactory]] = {".py": _python_backend}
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
    factory = _CUSTOM.get(extension) or _BUILTINS.get(extension) or _text_backend
    return _instantiate(extension, factory)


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
