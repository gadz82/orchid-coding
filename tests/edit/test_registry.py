"""Registry tests: extension selection, refusal and the v1 registration seam."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from orchid_coding.edit.applier import EditApplier
from orchid_coding.edit.ir import INVALID_EDIT, EditError, SymbolAnchor, SymbolEdit, sha256_text
from orchid_coding.edit.python_editor import PythonEditor
from orchid_coding.edit.registry import (
    UNSUPPORTED_FILE_TYPE,
    backend_for,
    backend_selector,
    register_backend,
    registered_extensions,
    unregister_backend,
)
from orchid_coding.edit.text_editor import TextEditor

PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "src" / "orchid_coding"


class _StubBackend:
    name = "stub"

    def __init__(self) -> None:
        self._inner = TextEditor()

    def anchor_text(self, source: str, edit: SymbolEdit, file: str = "<memory>") -> str:
        return self._inner.anchor_text(source, edit, file)

    def apply(self, source: str, edit: SymbolEdit, file: str = "<memory>") -> str:
        return self._inner.apply(source, edit, file)

    def validate(self, source: str, file: str = "<memory>") -> None:
        self._inner.validate(source, file)


class _OtherStubBackend(_StubBackend):
    name = "other"


class _FalsyStubBackend(_StubBackend):
    def __bool__(self) -> bool:
        return False


@pytest.fixture(autouse=True)
def _clean_custom_registrations() -> None:
    yield
    for extension in registered_extensions():
        unregister_backend(extension)


def test_python_files_use_the_python_backend() -> None:
    for path in ("pkg/mod.py", "pkg/mod.PY", "pkg/mod.pyi", "pkg/mod.pyw"):
        backend = backend_for(path)
        assert isinstance(backend, PythonEditor)
        assert backend.name == "python"


@pytest.mark.parametrize("path", ["config.yaml", "notes.unknown", "Makefile.am", "data.toml"])
def test_every_other_extension_uses_the_text_backend(path: str) -> None:
    backend = backend_for(path)

    assert isinstance(backend, TextEditor)
    assert backend.name == "text"


@pytest.mark.parametrize("path", ["Makefile", "pkg/Dockerfile", "pkg/trailing."])
def test_a_path_without_an_extension_is_refused(path: str) -> None:
    with pytest.raises(EditError) as caught:
        backend_for(path)

    assert caught.value.code == UNSUPPORTED_FILE_TYPE
    assert "no file extension" in caught.value.detail


@pytest.mark.parametrize("path", ["main.go", "main.rs", "app.ts", "app.js"])
def test_tree_sitter_extensions_select_the_optional_backend(path: str) -> None:
    backend = backend_for(path)

    assert backend.name == "text" or backend.name.startswith("tree_sitter:")


def test_a_binary_probe_is_refused_before_a_backend_is_chosen() -> None:
    with pytest.raises(EditError) as caught:
        backend_for("blob.dat", head=b"\x00\x01binary")

    assert caught.value.code == UNSUPPORTED_FILE_TYPE
    assert "binary" in caught.value.detail
    assert backend_for("blob.dat", head=b"plain text").name == "text"


def test_a_registered_backend_wins_for_its_extension() -> None:
    register_backend(".stub", _StubBackend)

    backend = backend_for("pkg/file.stub")

    assert isinstance(backend, _StubBackend)
    assert backend.name == "stub"
    assert ".stub" in registered_extensions()


def test_unregistering_restores_the_text_fallback() -> None:
    register_backend(".stub", _StubBackend)
    assert backend_for("file.stub").name == "stub"

    assert unregister_backend(".stub") is True
    assert backend_for("file.stub").name == "text"
    assert unregister_backend(".stub") is False


def test_a_registered_backend_is_used_by_the_applier(tmp_path: Path) -> None:
    register_backend(".stub", _StubBackend)
    source = "alpha\n"
    path = tmp_path / "mod.stub"
    path.write_text(source, encoding="utf-8")
    anchor = SymbolAnchor("mod.stub", "alpha", "function", content_hash=sha256_text("alpha\n"))

    result = EditApplier(tmp_path, backend_selector=backend_for).apply(SymbolEdit(anchor, "replace", "beta\n"))

    assert result.ok is True, result.error_detail
    assert result.resolved_by == "stub"
    assert path.read_text(encoding="utf-8") == "beta\n"


def test_backend_selector_edits_files_and_probes_their_head(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("alpha\n", encoding="utf-8")
    anchor = SymbolAnchor("notes.txt", "alpha", "function", content_hash=sha256_text("alpha\n"))

    result = EditApplier(tmp_path, backend_selector=backend_selector(tmp_path)).apply(
        SymbolEdit(anchor, "replace", "beta\n")
    )

    assert result.ok is True, result.error_detail
    assert result.resolved_by == "text"
    assert path.read_text(encoding="utf-8") == "beta\n"


def test_backend_selector_refuses_binary_before_the_applier_reads_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = b"\x00binary payload"
    path = tmp_path / "blob.rs"
    path.write_bytes(raw)
    anchor = SymbolAnchor("blob.rs", "", "module")

    def forbidden_read(_path: Path) -> bytes:
        raise AssertionError("the applier must not read the whole file")

    monkeypatch.setattr(Path, "read_bytes", forbidden_read)

    result = EditApplier(tmp_path, backend_selector=backend_selector(tmp_path)).apply(
        SymbolEdit(anchor, "replace", "fn main() {}\n")
    )

    assert result.ok is False
    assert result.error_code == UNSUPPORTED_FILE_TYPE
    assert "binary" in result.error_detail
    with path.open("rb") as handle:
        assert handle.read() == raw


def test_a_backend_instance_can_be_registered_and_is_reused() -> None:
    stub = _StubBackend()
    register_backend(".stub", stub)

    assert backend_for("file.stub") is stub


def test_a_falsy_backend_instance_does_not_fall_through() -> None:
    stub = _FalsyStubBackend()
    register_backend(".stub", stub)

    assert backend_for("file.stub") is stub


def test_duplicate_registration_requires_replace() -> None:
    register_backend(".stub", _StubBackend)

    with pytest.raises(ValueError):
        register_backend(".stub", _OtherStubBackend)

    register_backend(".stub", _OtherStubBackend, replace=True)
    assert backend_for("file.stub").name == "other"


def test_a_builtin_extension_requires_replace() -> None:
    with pytest.raises(ValueError):
        register_backend(".py", _StubBackend)

    register_backend(".py", _StubBackend, replace=True)
    assert backend_for("file.py").name == "stub"

    assert unregister_backend(".py") is True
    assert backend_for("file.py").name == "python"


@pytest.mark.parametrize("extension", ["py", ".", "", ".tar.gz", ".a/b", ".a\\b"])
def test_an_invalid_extension_is_rejected(extension: str) -> None:
    with pytest.raises(ValueError):
        register_backend(extension, _StubBackend)


def test_an_extension_is_normalized_to_lower_case() -> None:
    register_backend(".STUB", _StubBackend)

    assert backend_for("file.stub").name == "stub"
    assert ".stub" in registered_extensions()


def test_a_registration_that_is_not_a_backend_is_rejected() -> None:
    with pytest.raises(TypeError):
        register_backend(".bad", object())


def test_a_factory_returning_a_non_backend_is_a_typed_edit_error() -> None:
    register_backend(".bad", lambda: object())

    with pytest.raises(EditError) as caught:
        backend_for("file.bad")

    assert caught.value.code == INVALID_EDIT
    assert "does not implement" in caught.value.detail


def test_a_missing_optional_backend_is_a_typed_edit_error() -> None:
    def missing() -> object:
        raise ImportError("the optional parser is not installed")

    register_backend(".optional", missing)

    with pytest.raises(EditError) as caught:
        backend_for("file.optional")

    assert caught.value.code == INVALID_EDIT
    assert "ImportError" in caught.value.detail
    assert "optional parser is not installed" in caught.value.detail


def test_registry_imports_backends_lazily_and_never_tree_sitter() -> None:
    path = PACKAGE_ROOT / "edit" / "registry.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    module_imports: list[str] = []
    all_imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            all_imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            all_imports.append(node.module or "")
    for node in tree.body:
        if isinstance(node, ast.Import):
            module_imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module_imports.append(node.module or "")

    assert "python_editor" not in module_imports
    assert "text_editor" not in module_imports
    assert not any("tree_sitter" in module for module in all_imports)
