"""Applier tests: scope, stale hashes, atomic rollback and journal hashes."""

from __future__ import annotations

import ast
import os
import stat
from pathlib import Path

import pytest

from orchid_coding.edit import (
    ANCHOR_NOT_FOUND,
    DELETE_NOT_ALLOWED,
    INVALID_EDIT,
    OUT_OF_SCOPE_PATH,
    STALE_ANCHOR,
    EditApplier,
    EditError,
    PythonEditor,
    SymbolAnchor,
    SymbolEdit,
    sha256_bytes,
    sha256_text,
)

PACKAGE_ROOT = Path(__file__).resolve().parents[2] / "src" / "orchid_coding"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    return worktree


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _applier(root: Path, **kwargs: object) -> EditApplier:
    options: dict[str, object] = {
        "include": ("**/*",),
        "exclude": ("**/.git/**",),
    }
    options.update(kwargs)
    return EditApplier(root, **options)


def _anchor(root: Path, relative: str, symbol: str, kind: str, **kwargs: object) -> SymbolAnchor:
    source = (root / relative).read_bytes().decode("utf-8")
    probe = SymbolAnchor(relative, symbol, kind, **kwargs)  # type: ignore[arg-type]
    anchor_text = PythonEditor().anchor_text(source, SymbolEdit(probe, "replace", "x"), relative)
    return SymbolAnchor(relative, symbol, kind, content_hash=sha256_text(anchor_text), **kwargs)  # type: ignore[arg-type]


def _temps(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.name.endswith(".tmp")]


def _imported_modules(source: str, package: tuple[str, ...]) -> set[str]:
    """Resolve absolute and relative imports against the module's package."""

    tree = ast.parse(source)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: max(0, len(package) - (node.level - 1))]
                modules.add(".".join((*base, node.module)) if node.module else ".".join(base))
            elif node.module:
                modules.add(node.module)
    return modules


def test_import_scanner_resolves_relative_imports() -> None:
    source = "from ..store.base import CodingEdit\nfrom .ir import EditResult\nfrom .. import something\nimport os\n"

    assert _imported_modules(source, ("orchid_coding", "edit")) == {
        "orchid_coding.store.base",
        "orchid_coding.edit.ir",
        "orchid_coding",
        "os",
    }


def test_apply_replaces_the_symbol_and_reports_both_hashes(root: Path) -> None:
    source = "def f():\n    return 1\n"
    path = _write(root, "pkg/mod.py", source)
    anchor = _anchor(root, "pkg/mod.py", "f", "function")

    result = _applier(root).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    new_source = path.read_text(encoding="utf-8")
    assert result.ok is True
    assert result.file == "pkg/mod.py"
    assert result.symbol == "f"
    assert result.resolved_by == "python"
    assert result.error_code == ""
    assert result.before_sha == sha256_bytes(source.encode("utf-8"))
    assert result.applied_sha == sha256_bytes(new_source.encode("utf-8"))
    assert result.after_sha == result.applied_sha
    assert new_source == "def f():\n    return 2\n"
    assert _temps(root) == []


def test_stale_content_hash_is_refused_without_a_write(root: Path) -> None:
    source = "def f():\n    return 1\n"
    path = _write(root, "mod.py", source)
    anchor = SymbolAnchor("mod.py", "f", "function", content_hash="0" * 64)

    result = _applier(root).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is False
    assert result.error_code == STALE_ANCHOR
    assert result.resolved_by == "python"
    assert "re-read the file" in result.error_detail
    assert path.read_text(encoding="utf-8") == source
    assert _temps(root) == []


def test_an_absent_content_hash_is_accepted_as_unprotected(root: Path) -> None:
    source = "def f():\n    return 1\n"
    path = _write(root, "mod.py", source)
    anchor = SymbolAnchor("mod.py", "f", "function")

    result = _applier(root).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is True
    assert path.read_text(encoding="utf-8") == "def f():\n    return 2\n"


def test_include_scope_is_enforced_before_the_file_is_read(root: Path) -> None:
    source = "def f():\n    return 1\n"
    path = _write(root, "generated/mod.py", source)
    anchor = _anchor(root, "generated/mod.py", "f", "function")

    result = _applier(root, include=("src/**/*.py",)).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is False
    assert result.error_code == OUT_OF_SCOPE_PATH
    assert "target.include" in result.error_detail
    assert result.resolved_by == ""
    assert path.read_text(encoding="utf-8") == source


def test_exclude_scope_wins_over_include(root: Path) -> None:
    source = "def f():\n    return 1\n"
    path = _write(root, "vendor/lib.py", source)
    anchor = _anchor(root, "vendor/lib.py", "f", "function")

    result = _applier(root, include=("**/*.py",), exclude=("vendor/**",)).apply(
        SymbolEdit(anchor, "replace", "def f():\n    return 2")
    )

    assert result.ok is False
    assert result.error_code == OUT_OF_SCOPE_PATH
    assert "target.exclude" in result.error_detail
    assert result.resolved_by == ""
    assert path.read_text(encoding="utf-8") == source


def test_scope_is_checked_before_existence(root: Path) -> None:
    anchor = SymbolAnchor("generated/missing.py", "f", "function")

    result = _applier(root, include=("src/**/*.py",)).apply(SymbolEdit(anchor, "replace", "x = 1"))

    assert result.error_code == OUT_OF_SCOPE_PATH
    assert not (root / "generated").exists()


def test_failure_results_use_the_normalized_relative_path(root: Path) -> None:
    anchor = SymbolAnchor("generated//mod.py", "f", "function")

    result = _applier(root, include=("src/**/*.py",)).apply(SymbolEdit(anchor, "replace", "x = 1"))

    assert result.error_code == OUT_OF_SCOPE_PATH
    assert result.file == "generated/mod.py"


@pytest.mark.parametrize("file", ["/etc/passwd", "../outside.py", "pkg\\mod.py", "pkg/\x00mod.py", "."])
def test_paths_outside_the_worktree_are_refused(root: Path, file: str) -> None:
    anchor = SymbolAnchor(file, "f", "function")

    result = _applier(root).apply(SymbolEdit(anchor, "replace", "x = 1"))

    assert result.ok is False
    assert result.error_code == OUT_OF_SCOPE_PATH
    assert _temps(root) == []


def test_a_symlink_that_escapes_the_worktree_is_refused(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("def f():\n    return 1\n", encoding="utf-8")
    try:
        (root / "link.py").symlink_to(outside)
    except OSError as exc:  # pragma: no cover - platform policy
        pytest.skip(f"symlinks unavailable: {exc}")
    anchor = SymbolAnchor("link.py", "f", "function")

    result = _applier(root).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.error_code == OUT_OF_SCOPE_PATH
    assert outside.read_text(encoding="utf-8") == "def f():\n    return 1\n"


def test_a_file_symlink_to_an_excluded_target_is_refused(root: Path) -> None:
    source = "def f():\n    return 1\n"
    target = _write(root, "vendor/lib.py", source)
    try:
        (root / "app.py").symlink_to(target)
    except OSError as exc:  # pragma: no cover - platform policy
        pytest.skip(f"symlinks unavailable: {exc}")
    anchor = _anchor(root, "app.py", "f", "function")

    result = _applier(root, include=("**/*.py",), exclude=("vendor/**",)).apply(
        SymbolEdit(anchor, "replace", "def f():\n    return 2")
    )

    assert result.ok is False
    assert result.error_code == OUT_OF_SCOPE_PATH
    assert "symlink" in result.error_detail
    assert result.resolved_by == ""
    assert target.read_bytes() == source.encode("utf-8")
    assert (root / "app.py").read_bytes() == source.encode("utf-8")


def test_a_directory_symlink_to_an_excluded_tree_is_refused(root: Path) -> None:
    source = "def f():\n    return 1\n"
    target = _write(root, "shared/lib.py", source)
    try:
        (root / "linked").symlink_to(root / "shared", target_is_directory=True)
    except OSError as exc:  # pragma: no cover - platform policy
        pytest.skip(f"symlinks unavailable: {exc}")
    anchor = _anchor(root, "linked/lib.py", "f", "function")

    result = _applier(root, include=("**/*.py",), exclude=("shared/**",)).apply(
        SymbolEdit(anchor, "replace", "def f():\n    return 2")
    )

    assert result.ok is False
    assert result.error_code == OUT_OF_SCOPE_PATH
    assert "symlink" in result.error_detail
    assert result.resolved_by == ""
    assert target.read_bytes() == source.encode("utf-8")


def test_a_missing_file_is_an_anchor_failure(root: Path) -> None:
    anchor = SymbolAnchor("pkg/missing.py", "f", "function")

    result = _applier(root).apply(SymbolEdit(anchor, "replace", "x = 1"))

    assert result.ok is False
    assert result.error_code == ANCHOR_NOT_FOUND
    assert "does not exist" in result.error_detail


def test_delete_is_refused_by_default_and_unchanged(root: Path) -> None:
    source = "def f():\n    return 1\n"
    path = _write(root, "mod.py", source)
    anchor = _anchor(root, "mod.py", "f", "function")

    result = _applier(root).apply(SymbolEdit(anchor, "delete", ""))

    assert result.ok is False
    assert result.error_code == DELETE_NOT_ALLOWED
    assert result.resolved_by == "python"
    assert path.read_text(encoding="utf-8") == source


def test_delete_is_allowed_when_the_target_permits_it(root: Path) -> None:
    path = _write(root, "mod.py", "def f():\n    return 1\n\ndef g():\n    return 2\n")
    anchor = _anchor(root, "mod.py", "f", "function")

    result = _applier(root, allow_delete=True).apply(SymbolEdit(anchor, "delete", ""))

    assert result.ok is True
    assert path.read_text(encoding="utf-8") == "def g():\n    return 2\n"


def test_delete_module_with_permission_keeps_an_empty_file(root: Path) -> None:
    path = _write(root, "mod.py", "x = 1\n")
    anchor = _anchor(root, "mod.py", "", "module")

    result = _applier(root, allow_delete=True).apply(SymbolEdit(anchor, "delete", ""))

    assert result.ok is True
    assert path.read_text(encoding="utf-8") == ""


def test_invalid_body_leaves_the_file_untouched_and_reports_a_position(root: Path) -> None:
    source = "class C:\n    pass\n"
    path = _write(root, "mod.py", source)
    anchor = _anchor(root, "mod.py", "C", "type")

    result = _applier(root).apply(SymbolEdit(anchor, "replace", "class C:"))

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert result.error_line is not None
    assert result.error_column is not None
    assert result.resolved_by == "python"
    assert path.read_text(encoding="utf-8") == source
    assert _temps(root) == []


def test_syntax_error_elsewhere_is_refused_before_the_anchor_resolves(root: Path) -> None:
    source = "def good():\n    return 1\n\ndef broken(:\n    pass\n"
    path = _write(root, "mod.py", source)
    anchor = SymbolAnchor("mod.py", "good", "function")

    result = _applier(root).apply(SymbolEdit(anchor, "replace", "def good():\n    return 2"))

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert result.error_line == 4
    assert result.error_column is not None
    assert path.read_text(encoding="utf-8") == source


def test_a_non_utf8_file_is_refused_without_a_write(root: Path) -> None:
    raw = b"def f():\n    return '\xff'\n"
    path = root / "mod.py"
    path.write_bytes(raw)
    anchor = SymbolAnchor("mod.py", "f", "function")

    result = _applier(root).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert "not valid UTF-8" in result.error_detail
    assert path.read_bytes() == raw
    assert _temps(root) == []


def test_a_span_with_mixed_line_endings_is_refused_without_a_write(root: Path) -> None:
    source = "def f():\r\n    return 1\n\nx = 2\n"
    path = root / "mod.py"
    path.write_bytes(source.encode("utf-8"))
    anchor = _anchor(root, "mod.py", "f", "function")

    result = _applier(root).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert "mixes line endings" in result.error_detail
    assert path.read_bytes() == source.encode("utf-8")
    assert _temps(root) == []


def test_validation_failure_after_staging_removes_the_temp_file(root: Path) -> None:
    source = "def f():\n    return 1\n"
    path = _write(root, "mod.py", source)
    anchor = _anchor(root, "mod.py", "f", "function")

    class _FailingValidation:
        name = "python"

        def __init__(self) -> None:
            self._inner = PythonEditor()

        def anchor_text(self, source: str, edit: SymbolEdit, file: str) -> str:
            return self._inner.anchor_text(source, edit, file)

        def apply(self, source: str, edit: SymbolEdit, file: str) -> str:
            return self._inner.apply(source, edit, file)

        def validate(self, source: str, file: str) -> None:
            raise EditError(INVALID_EDIT, "forced validation failure", line=1, column=1)

    result = _applier(root, backend=_FailingValidation()).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert result.error_detail == "forced validation failure"
    assert path.read_text(encoding="utf-8") == source
    assert _temps(root) == []


def test_a_replace_failure_rolls_back_and_removes_the_temp_file(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = "def f():\n    return 1\n"
    path = _write(root, "mod.py", source)
    anchor = _anchor(root, "mod.py", "f", "function")

    def failing_replace(_source: object, _destination: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("orchid_coding.edit.applier.os.replace", failing_replace)

    result = _applier(root).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert "disk full" in result.error_detail
    assert path.read_text(encoding="utf-8") == source
    assert _temps(root) == []


def test_the_temp_file_is_a_sibling_and_the_mode_is_preserved(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = "def f():\n    return 1\n"
    path = _write(root, "pkg/mod.py", source)
    path.chmod(0o640)
    anchor = _anchor(root, "pkg/mod.py", "f", "function")
    real_replace = os.replace
    seen: dict[str, Path] = {}

    def spy_replace(source_path: str, destination: str) -> None:
        seen["source"] = Path(source_path)
        seen["destination"] = Path(destination)
        real_replace(source_path, destination)

    monkeypatch.setattr("orchid_coding.edit.applier.os.replace", spy_replace)

    result = _applier(root).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is True
    assert seen["source"].parent == seen["destination"].parent == path.parent
    assert not seen["source"].exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert _temps(root) == []


def test_backend_selector_receives_the_repository_relative_path(root: Path) -> None:
    _write(root, "pkg/mod.py", "def f():\n    return 1\n")
    anchor = _anchor(root, "pkg/mod.py", "f", "function")
    seen: list[str] = []

    def selector(relative: str) -> PythonEditor:
        seen.append(relative)
        return PythonEditor()

    result = _applier(root, backend_selector=selector).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is True
    assert seen == ["pkg/mod.py"]


def test_a_selector_exception_becomes_an_invalid_edit(root: Path) -> None:
    _write(root, "mod.py", "def f():\n    return 1\n")
    anchor = _anchor(root, "mod.py", "f", "function")

    def selector(relative: str) -> PythonEditor:
        raise KeyError(f"no backend for {relative}")

    result = _applier(root, backend_selector=selector).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert "KeyError" in result.error_detail
    assert "no backend for mod.py" in result.error_detail
    assert result.file == "mod.py"
    assert result.resolved_by == ""


def test_a_selector_returning_none_is_an_invalid_edit(root: Path) -> None:
    _write(root, "mod.py", "def f():\n    return 1\n")
    anchor = _anchor(root, "mod.py", "f", "function")

    def selector(relative: str) -> PythonEditor:
        return None  # type: ignore[return-value]

    result = _applier(root, backend_selector=selector).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert "no backend" in result.error_detail
    assert result.resolved_by == ""


def test_a_backend_returning_none_is_an_invalid_edit(root: Path) -> None:
    source = "def f():\n    return 1\n"
    path = _write(root, "mod.py", source)
    anchor = _anchor(root, "mod.py", "f", "function")

    class _NoneBackend:
        name = "python"

        def anchor_text(self, source: str, edit: SymbolEdit, file: str) -> str:
            return None  # type: ignore[return-value]

        def apply(self, source: str, edit: SymbolEdit, file: str) -> str:
            return ""

        def validate(self, source: str, file: str) -> None:
            pass

    result = _applier(root, backend=_NoneBackend()).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert "NoneType" in result.error_detail
    assert path.read_bytes() == source.encode("utf-8")


def test_a_backend_exception_becomes_an_invalid_edit(root: Path) -> None:
    source = "def f():\n    return 1\n"
    path = _write(root, "mod.py", source)
    anchor = _anchor(root, "mod.py", "f", "function")

    class _Exploding:
        name = "python"

        def anchor_text(self, source: str, edit: SymbolEdit, file: str) -> str:
            raise RuntimeError("kaboom")

        def apply(self, source: str, edit: SymbolEdit, file: str) -> str:
            raise AssertionError("apply must not run")

        def validate(self, source: str, file: str) -> None:
            raise AssertionError("validate must not run")

    result = _applier(root, backend=_Exploding()).apply(SymbolEdit(anchor, "replace", "def f():\n    return 2"))

    assert result.ok is False
    assert result.error_code == INVALID_EDIT
    assert "RuntimeError" in result.error_detail
    assert "kaboom" in result.error_detail
    assert path.read_bytes() == source.encode("utf-8")


def test_self_replacement_property_is_byte_identical_through_the_applier(root: Path) -> None:
    source = """\
import functools


@functools.cache
def compute(x):
    return x + 1


class Outer:
    class Inner:
        def method(self):
            return 1

        @property
        def value(self):
            return 2


handler = lambda value: value + 1
"""
    path = _write(root, "pkg/mod.py", source)
    applier = _applier(root)
    anchors = [
        ("", "module"),
        ("compute", "function"),
        ("Outer", "type"),
        ("Outer.Inner.method", "method"),
        ("Outer.Inner.value", "method"),
        ("handler", "function"),
    ]

    for symbol, kind in anchors:
        anchor = _anchor(root, "pkg/mod.py", symbol, kind)
        anchor_text = PythonEditor().anchor_text(
            path.read_bytes().decode("utf-8"),
            SymbolEdit(SymbolAnchor("pkg/mod.py", symbol, kind), "replace", "x"),  # type: ignore[arg-type]
            "pkg/mod.py",
        )
        result = applier.apply(SymbolEdit(anchor, "replace", anchor_text))
        assert result.ok is True, result.error_detail
        assert result.before_sha == result.applied_sha
        assert path.read_bytes().decode("utf-8") == source


def test_append_module_through_the_applier(root: Path) -> None:
    path = _write(root, "mod.py", "x = 1\n")
    anchor = _anchor(root, "mod.py", "", "module")

    result = _applier(root).apply(SymbolEdit(anchor, "append_module", "y = 2"))

    assert result.ok is True
    assert path.read_text(encoding="utf-8") == "x = 1\ny = 2\n"


def test_the_applier_has_no_store_or_direct_pydantic_dependency() -> None:
    path = PACKAGE_ROOT / "edit" / "applier.py"
    modules = _imported_modules(path.read_text(encoding="utf-8"), ("orchid_coding", "edit"))

    assert not any(module == "orchid_coding.store" or module.startswith("orchid_coding.store.") for module in modules)
    assert not any(module.split(".")[0] in {"pydantic", "docker", "libcst"} for module in modules)
    # The shared glob matcher is the accepted transitive import: it is stdlib-only, while
    # importing it also executes config/__init__, which pulls the Pydantic schema.
    assert "orchid_coding.config.globs" in modules
