"""Architecture boundaries for the coding package.

These tests are intentionally static: they read the source instead of importing
it, so a forbidden dependency fails even when the import sits behind a lazy
branch.
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterator
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "orchid_coding"
FORBIDDEN_PACKAGES = {
    "docker",
    "orchid_api",
    "orchid_cli",
    "orchid_storage_postgres",
    "orchid_storage_sqlite",
}


def _source_files() -> Iterator[Path]:
    yield from sorted(PACKAGE_ROOT.rglob("*.py"))


def _imports(path: Path) -> Iterator[tuple[str, bool]]:
    """Yield ``(module, is_relative)`` for every import in a source file."""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, False
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                yield node.module or "", True
            elif node.module:
                yield node.module, False


def test_package_never_imports_the_api_or_the_cli() -> None:
    offenders: list[str] = []
    for path in _source_files():
        for module, relative in _imports(path):
            if not relative and module.split(".")[0] in {"orchid_api", "orchid_cli"}:
                offenders.append(f"{path.relative_to(PACKAGE_ROOT)} imports {module}")

    assert offenders == []


def test_package_never_imports_a_storage_plugin_or_docker() -> None:
    offenders: list[str] = []
    for path in _source_files():
        for module, relative in _imports(path):
            if not relative and module.split(".")[0] in FORBIDDEN_PACKAGES:
                offenders.append(f"{path.relative_to(PACKAGE_ROOT)} imports {module}")

    assert offenders == []


def test_orchid_ai_is_imported_through_public_modules_only() -> None:
    offenders: list[str] = []
    for path in _source_files():
        for module, relative in _imports(path):
            if relative or not (module == "orchid_ai" or module.startswith("orchid_ai.")):
                continue
            parts = module.split(".")
            if len(parts) > 1 and parts[1] == "core":
                offenders.append(f"{path.relative_to(PACKAGE_ROOT)} imports internal {module}")
            if any(part.startswith("_") for part in parts[1:]):
                offenders.append(f"{path.relative_to(PACKAGE_ROOT)} imports private {module}")

    assert offenders == []


def test_config_schema_does_not_import_the_store() -> None:
    schema = PACKAGE_ROOT / "config" / "schema.py"

    forbidden = [
        module for module, relative in _imports(schema) if not relative and module.startswith("orchid_coding.store")
    ]

    assert forbidden == []


def test_store_base_is_stdlib_only() -> None:
    base = PACKAGE_ROOT / "store" / "base.py"

    imports = list(_imports(base))
    assert [(module, relative) for module, relative in imports if relative] == []
    non_stdlib = [module for module, _ in imports if module.split(".")[0] not in sys.stdlib_module_names]

    assert non_stdlib == []
