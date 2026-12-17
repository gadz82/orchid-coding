"""Architecture boundaries for the coding package.

These tests are intentionally static: they read the source instead of importing
it, so a forbidden dependency fails even when the import sits behind a lazy
branch.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import tomllib
from collections.abc import Iterator, Sequence
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "orchid_coding"
PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
FORBIDDEN_PACKAGES = {
    "docker",
    "orchid_api",
    "orchid_cli",
    "orchid_storage_postgres",
    "orchid_storage_sqlite",
}
FORBIDDEN_PROVIDER_PACKAGES = {
    "anthropic",
    "cohere",
    "google",
    "groq",
    "huggingface_hub",
    "litellm",
    "mistralai",
    "ollama",
    "openai",
    "vertexai",
}
VARIABLE_DYNAMIC_IMPORT_ALLOWLIST = {"edit/tree_sitter_editor.py"}
V2_STDLIB_ONLY_MODULES = (
    "report/integrity.py",
    "cli/theme.py",
    "run/events.py",
    "symbols/incremental.py",
    "cli/progress.py",
)
V2_PUBLIC_FRAMEWORK_MODULES = (
    "config/preset.py",
    "cli/render.py",
    "council/__init__.py",
    "council/agents.py",
    "council/judge.py",
    "council/pipeline.py",
    "council/runtime.py",
    "council/steps.py",
    "decisions/__init__.py",
    "decisions/decision_points.py",
    "decisions/runner.py",
    "review/__init__.py",
    "review/pool.py",
)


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


def _resolve_from_targets(
    module_parts: Sequence[str],
    level: int,
    module: str | None,
    aliases: Sequence[str] = (),
) -> list[str]:
    """Resolve a relative ImportFrom (including ``from .. import alias``) to modules."""

    if level == 0:
        if module is None:
            return [alias for alias in aliases]
        return [module, *(f"{module}.{alias}" for alias in aliases)]
    package = list(module_parts[:-1])
    drop = level - 1
    base_parts = (
        package[: len(package) - drop] if drop and drop <= len(package) else ([] if drop > len(package) else package)
    )
    base = ".".join(base_parts)
    if module:
        return [f"{base}.{module}" if base else module]
    return [f"{base}.{alias}" if base else alias for alias in aliases]


def _resolved_imports_from_tree(tree: ast.AST, module_parts: Sequence[str]) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            yield from _resolve_from_targets(
                module_parts,
                node.level,
                node.module,
                tuple(alias.name for alias in node.names),
            )


def _resolved_imports(path: Path) -> Iterator[str]:
    """Yield absolute module targets, resolving relative imports and alias imports."""

    module_parts = list(path.resolve().relative_to(PACKAGE_ROOT.parent).with_suffix("").parts)
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    yield from _resolved_imports_from_tree(tree, module_parts)


def _dynamic_import_calls(path: Path) -> Iterator[tuple[str | None, bool]]:
    """Yield ``(constant_target, is_variable)`` for dynamic import calls."""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    func_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "importlib.import_module":
                    func_aliases.add(alias.asname or "import_module")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "importlib":
            for alias in node.names:
                if alias.name in {"import_module", "__import__"}:
                    func_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "builtins":
            for alias in node.names:
                if alias.name == "__import__":
                    func_aliases.add(alias.asname or alias.name)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            is_dynamic = func.id in {"import_module", "__import__"} or func.id in func_aliases
        elif isinstance(func, ast.Attribute):
            is_dynamic = func.attr in {"import_module", "__import__"}
        else:
            is_dynamic = False
        if not is_dynamic:
            continue
        target_node: ast.AST | None = node.args[0] if node.args else None
        if target_node is None:
            keyword = next((kw.value for kw in node.keywords if kw.arg == "name"), None)
            target_node = keyword
        if isinstance(target_node, ast.Constant) and isinstance(target_node.value, str):
            yield target_node.value, False
        else:
            yield None, True


def _is_provider_module(module: str) -> bool:
    root = module.split(".")[0]
    if root == "langchain_core":
        return False
    if root == "langchain" or root.startswith("langchain_"):
        return True
    return root in FORBIDDEN_PROVIDER_PACKAGES


def test_provider_and_vendor_ai_packages_are_never_imported() -> None:
    offenders: list[str] = []
    for path in _source_files():
        relative = path.relative_to(PACKAGE_ROOT).as_posix()
        for module in _resolved_imports(path):
            if _is_provider_module(module):
                offenders.append(f"{relative} imports provider {module}")
        for target, is_variable in _dynamic_import_calls(path):
            if is_variable:
                if relative not in VARIABLE_DYNAMIC_IMPORT_ALLOWLIST:
                    offenders.append(f"{relative} dynamically imports an uninspected variable module")
                continue
            assert target is not None
            if _is_provider_module(target):
                offenders.append(f"{relative} dynamically imports provider {target}")
            root = target.split(".")[0]
            if root in FORBIDDEN_PACKAGES and not (root == "docker" and relative == "sandbox/docker.py"):
                offenders.append(f"{relative} dynamically imports {target}")
            if root in {"orchid_api", "orchid_cli"}:
                offenders.append(f"{relative} dynamically imports {target}")

    assert offenders == []


def test_fastapi_and_starlette_are_confined_to_the_api_adapter() -> None:
    offenders: list[str] = []
    for path in _source_files():
        relative = path.relative_to(PACKAGE_ROOT)
        for module in _resolved_imports(path):
            if module.split(".")[0] in {"fastapi", "starlette"} and relative.parts[0] != "api":
                offenders.append(f"{relative.as_posix()} imports {module}")
        for target, is_variable in _dynamic_import_calls(path):
            if is_variable:
                if relative.as_posix() not in VARIABLE_DYNAMIC_IMPORT_ALLOWLIST:
                    offenders.append(f"{relative.as_posix()} dynamically imports an uninspected variable module")
                continue
            assert target is not None
            if target.split(".")[0] in {"fastapi", "starlette"} and relative.parts[0] != "api":
                offenders.append(f"{relative.as_posix()} dynamically imports {target}")

    assert offenders == []


def test_api_and_cli_never_import_each_other() -> None:
    offenders: list[str] = []
    for path in _source_files():
        relative = path.relative_to(PACKAGE_ROOT)
        if relative.parts[0] not in {"api", "cli"}:
            continue
        other = "cli" if relative.parts[0] == "api" else "api"
        for module in _resolved_imports(path):
            if module == f"orchid_coding.{other}" or module.startswith(f"orchid_coding.{other}."):
                offenders.append(f"{relative.as_posix()} imports {module}")
        for target, is_variable in _dynamic_import_calls(path):
            if is_variable:
                offenders.append(f"{relative.as_posix()} dynamically imports an uninspected variable module")
                continue
            assert target is not None
            if target == f"orchid_coding.{other}" or target.startswith(f"orchid_coding.{other}."):
                offenders.append(f"{relative.as_posix()} dynamically imports {target}")

    assert offenders == []


def test_relative_and_absolute_import_resolution_catches_package_alias_bypasses() -> None:
    assert _resolve_from_targets(["orchid_coding", "api", "router"], 2, None, ("cli",)) == ["orchid_coding.cli"]
    assert _resolve_from_targets(["orchid_coding", "cli", "app"], 2, None, ("api",)) == ["orchid_coding.api"]
    assert _resolve_from_targets(["orchid_coding", "api", "router"], 1, "cli", ("app",)) == ["orchid_coding.api.cli"]
    assert _resolve_from_targets(["orchid_coding", "api", "router"], 0, "orchid_coding", ("cli",)) == [
        "orchid_coding",
        "orchid_coding.cli",
    ]
    assert _resolve_from_targets(["orchid_coding", "cli", "app"], 0, "orchid_coding", ("api",)) == [
        "orchid_coding",
        "orchid_coding.api",
    ]
    tree = ast.parse("from orchid_coding import cli\nfrom .. import api\n")
    assert list(_resolved_imports_from_tree(tree, ["orchid_coding", "cli", "app"])) == [
        "orchid_coding",
        "orchid_coding.cli",
        "orchid_coding.api",
    ]


def test_package_import_does_not_load_optional_or_provider_modules(tmp_path: Path) -> None:
    package_src = PACKAGE_ROOT.parent
    env = os.environ.copy()
    env["PYTHONPATH"] = str(package_src)
    forbidden = [
        "fastapi",
        "docker",
        "litellm",
        "ollama",
        "openai",
        "anthropic",
        "langchain_openai",
        "langchain_anthropic",
        "langchain_ollama",
        "langchain_community",
        "orchid_api",
        "orchid_cli",
        "orchid_storage_postgres",
        "orchid_storage_sqlite",
    ]
    code = (
        "import sys\n"
        "import orchid_coding\n"
        f"forbidden = {forbidden!r}\n"
        "loaded = sorted(name for name in forbidden if name in sys.modules or any(key.startswith(name + '.') for key in sys.modules))\n"
        "assert loaded == [], loaded\n"
        "assert 'orchid_coding.api.router' not in sys.modules\n"
        "assert 'orchid_coding.cli.app' not in sys.modules\n"
    )

    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr


def test_v2_stdlib_only_modules_keep_a_stdlib_and_local_import_budget() -> None:
    offenders: list[str] = []
    for relative in V2_STDLIB_ONLY_MODULES:
        path = PACKAGE_ROOT / relative
        assert path.is_file(), f"missing v2 module {relative}"
        for module, is_relative in _imports(path):
            if is_relative:
                continue
            if module.split(".")[0] not in sys.stdlib_module_names:
                offenders.append(f"{relative} imports {module}")

    assert offenders == []


def test_v2_framework_modules_only_import_public_orchid_ai_and_stdlib() -> None:
    allowed_external = {"orchid_ai", "pydantic"}
    offenders: list[str] = []
    for relative in V2_PUBLIC_FRAMEWORK_MODULES:
        path = PACKAGE_ROOT / relative
        assert path.is_file(), f"missing v2 module {relative}"
        for module, is_relative in _imports(path):
            if is_relative:
                continue
            root = module.split(".")[0]
            if root in sys.stdlib_module_names or root in allowed_external:
                continue
            offenders.append(f"{relative} imports {module}")

    assert offenders == []


def test_runtime_dependencies_and_optional_extras_are_unchanged() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]

    assert project["requires-python"] == ">=3.11"
    assert project["dependencies"] == [
        "orchid-ai>=1.15.0",
        "pydantic>=2,<3",
        "typer>=0.12,<1",
        "aiosqlite>=0.20,<1",
        "pyyaml>=6,<7",
    ]
    assert project["optional-dependencies"] == {
        "docker": ["docker>=7,<8"],
        "api": ["fastapi>=0.115,<1"],
        "treesitter": [
            "tree-sitter>=0.25,<0.26",
            "tree-sitter-go>=0.25,<0.26",
            "tree-sitter-javascript>=0.25,<0.26",
            "tree-sitter-rust>=0.24,<0.25",
            "tree-sitter-typescript>=0.23,<0.24",
        ],
        "dev": [
            "fastapi>=0.115,<1",
            "pytest>=8.0",
            "pytest-asyncio>=0.25.0",
            "pytest-cov>=6.0",
            "ruff>=0.9.0",
        ],
    }
