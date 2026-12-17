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
from collections.abc import Iterator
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
FORBIDDEN_PROVIDER_PREFIXES = (
    "langchain_anthropic",
    "langchain_cohere",
    "langchain_community",
    "langchain_google",
    "langchain_groq",
    "langchain_mistralai",
    "langchain_ollama",
    "langchain_openai",
)
V2_STDLIB_ONLY_MODULES = (
    "report/integrity.py",
    "cli/theme.py",
    "run/events.py",
    "symbols/incremental.py",
    "cli/progress.py",
)
V2_PUBLIC_FRAMEWORK_MODULES = (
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


def _dynamic_import_targets(path: Path) -> Iterator[str]:
    """Yield constant module names passed to importlib.import_module/__import__."""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
        if name not in {"import_module", "__import__"}:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            yield first.value


def _is_provider_module(module: str) -> bool:
    root = module.split(".")[0]
    return root in FORBIDDEN_PROVIDER_PACKAGES or any(
        module == prefix or module.startswith(f"{prefix}.") for prefix in FORBIDDEN_PROVIDER_PREFIXES
    )


def test_provider_and_vendor_ai_packages_are_never_imported() -> None:
    offenders: list[str] = []
    for path in _source_files():
        relative = path.relative_to(PACKAGE_ROOT).as_posix()
        for module, is_relative in _imports(path):
            if not is_relative and _is_provider_module(module):
                offenders.append(f"{relative} imports provider {module}")
        for target in _dynamic_import_targets(path):
            if _is_provider_module(target):
                offenders.append(f"{relative} dynamically imports provider {target}")

    assert offenders == []


def test_fastapi_and_starlette_are_confined_to_the_api_adapter() -> None:
    offenders: list[str] = []
    for path in _source_files():
        relative = path.relative_to(PACKAGE_ROOT)
        for module, is_relative in _imports(path):
            if is_relative:
                continue
            if module.split(".")[0] in {"fastapi", "starlette"} and relative.parts[0] != "api":
                offenders.append(f"{relative.as_posix()} imports {module}")

    assert offenders == []


def test_api_and_cli_never_import_each_other() -> None:
    offenders: list[str] = []
    for path in _source_files():
        relative = path.relative_to(PACKAGE_ROOT)
        if relative.parts[0] not in {"api", "cli"}:
            continue
        other = "cli" if relative.parts[0] == "api" else "api"
        for module, is_relative in _imports(path):
            root = module.split(".")[0]
            if root == f"orchid_coding.{other}" or root == other and is_relative:
                offenders.append(f"{relative.as_posix()} imports {module}")
            if not is_relative and module.startswith(f"orchid_coding.{other}"):
                offenders.append(f"{relative.as_posix()} imports {module}")

    assert offenders == []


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

    assert project["dependencies"] == [
        "orchid-ai>=1.15.0",
        "pydantic>=2,<3",
        "typer>=0.12,<1",
        "aiosqlite>=0.20,<1",
        "pyyaml>=6,<7",
    ]
    extras = project["optional-dependencies"]
    assert set(extras) == {"docker", "api", "treesitter", "dev"}
