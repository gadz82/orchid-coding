"""Context assembler: shares, body integrity, omissions and manifest."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from orchid_coding.config.schema import ContextConfig
from orchid_coding.context import (
    SEGMENTS,
    ContextAssembler,
    ContextBudget,
    ContextManifest,
    elide_middle,
)
from orchid_coding.edit.ir import EditError
from orchid_coding.symbols import FileEntry, RepoMap, SymbolEntry


@dataclass(frozen=True)
class Task:
    goal: str
    acceptance: tuple[str, ...] = ()
    target_paths: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()


class FakeReader:
    def __init__(self, bodies: dict[str, str]) -> None:
        self.bodies = bodies
        self.reads: list[str] = []

    def read(self, symbol: SymbolEntry) -> str:
        self.reads.append(symbol.qualname)
        return self.bodies[symbol.qualname]


def _symbol(
    path: str,
    qualname: str,
    *,
    signature: str | None = None,
    lineno: int = 1,
    kind: str = "function",
) -> SymbolEntry:
    return SymbolEntry(
        path=path,
        qualname=qualname,
        kind=kind,  # type: ignore[arg-type]
        lineno=lineno,
        end_lineno=lineno + 1,
        signature=signature or f"def {qualname}() -> None",
        resolved_by="python",
    )


def _file(path: str, *symbols: SymbolEntry) -> FileEntry:
    return FileEntry(path=path, module_doc="", imports=(), symbols=symbols, resolved_by="python")


def _map(*files: FileEntry) -> RepoMap:
    return RepoMap(root=Path("/repo"), files=tuple(files))


def _assembler(
    *,
    total: int = 1000,
    reader: FakeReader | None = None,
) -> ContextAssembler:
    return ContextAssembler(
        budget=ContextBudget.from_config(ContextConfig(total_tokens=total)),
        body_reader=reader,
        token_counter=len,
    )


SMALL_BODY = "def small():\n    return 1\n"
OTHER_BODY = "def other():\n    return 2\n"
BIG_BODY = "BIG-BODY-START\n" + "x" * 300 + "\nBIG-MIDDLE\n" + "x" * 300 + "\nBIG-BODY-END"


# ── Budget primitives ─────────────────────────────────────────────────────


def test_elide_middle_keeps_the_marker_and_fits_the_budget() -> None:
    text = "head-" + "x" * 200 + "-tail"

    fitted, truncated = elide_middle(text, max_tokens=60, counter=len)

    assert truncated is True
    assert "[middle elided]" in fitted
    assert len(fitted) <= 60
    assert fitted.startswith("head-")
    assert fitted.endswith("-tail")


def test_elide_middle_leaves_a_fitting_text_alone() -> None:
    fitted, truncated = elide_middle("short", max_tokens=10, counter=len)

    assert fitted == "short"
    assert truncated is False


def test_elide_middle_handles_empty_and_marker_too_large() -> None:
    assert elide_middle("", max_tokens=10, counter=len) == ("", False)
    assert elide_middle("x" * 100, max_tokens=0, counter=len) == ("", True)
    fitted, truncated = elide_middle("x" * 100, max_tokens=5, counter=len)

    assert fitted == ""
    assert truncated is True


def test_elide_middle_respects_a_non_additive_floor_counter() -> None:
    counter = lambda value: len(value) // 4

    fitted, truncated = elide_middle("x" * 1000, max_tokens=86, counter=counter)

    assert truncated is True
    assert counter(fitted) <= 86
    assert "[middle elided]" in fitted


def test_the_budget_allocates_each_share() -> None:
    budget = ContextBudget.from_config(ContextConfig(total_tokens=1000))

    assert budget.limit("instructions") == 50
    assert budget.limit("task") == 100
    assert budget.limit("repo_map") == 150
    assert budget.limit("symbols") == 450
    assert budget.limit("attempts") == 150
    assert budget.limit("tool_output") == 100


def test_the_budget_rejects_invalid_shares() -> None:
    shares = ContextConfig(total_tokens=10).shares.model_dump()

    with pytest.raises(ValueError):
        ContextBudget(total_tokens=10, shares={name: shares[name] * 0.9 for name in SEGMENTS})
    with pytest.raises(ValueError):
        ContextBudget(total_tokens=10, shares={**shares, "extra": 0.0})
    with pytest.raises(ValueError):
        ContextBudget(total_tokens=10, shares={**shares, "symbols": 1.0})


# ── Assembler ─────────────────────────────────────────────────────────────


def test_each_segment_stays_within_its_declared_share() -> None:
    reader = FakeReader({"small": SMALL_BODY, "other": OTHER_BODY})
    repo_map = _map(_file("src/app.py", _symbol("src/app.py", "small")))
    assembler = _assembler(reader=reader)
    task = Task(
        goal="Add pagination",
        acceptance=("pytest tests/test_users.py",),
        target_paths=("src/app.py",),
        constraints=("no new dependency",),
    )

    assembled = assembler.assemble(
        task=task,
        instructions="Follow the repository style.",
        repo_map=repo_map,
        symbols=repo_map.symbols,
        attempts=("first failure",),
        tool_outputs=("tool output",),
    )

    for name, tokens in assembled.manifest.segment_tokens.items():
        assert tokens <= assembler.budget.limit(name)
    assert assembled.manifest.segment_tokens["symbols"] > 0
    assert assembled.manifest.segment_tokens["task"] > 0
    assert assembled.manifest.segment_tokens["repo_map"] > 0
    assert sum(assembled.manifest.segment_tokens.values()) <= 1000


def test_an_oversized_symbol_is_omitted_whole_and_recorded() -> None:
    reader = FakeReader({"small": SMALL_BODY, "big": BIG_BODY})
    repo_map = _map(
        _file("src/small.py", _symbol("src/small.py", "small")),
        _file("src/big.py", _symbol("src/big.py", "big")),
    )
    assembler = _assembler(reader=reader)
    task = Task(goal="Use the small helper", target_paths=("src/small.py",))

    assembled = assembler.assemble(task=task, repo_map=repo_map, symbols=repo_map.symbols)

    assert "BIG-BODY-START" not in assembled.text
    assert "BIG-MIDDLE" not in assembled.text
    assert "BIG-BODY-END" not in assembled.text
    assert SMALL_BODY in assembled.text
    assert "CONTEXT IS PARTIAL" in assembled.text
    assert assembled.manifest.partial is True
    included = {item["qualname"] for item in assembled.manifest.included}
    dropped = {item["qualname"]: item["reason"] for item in assembled.manifest.dropped if item.get("kind") == "symbol"}
    assert included == {"small"}
    assert dropped["big"] == "budget"


def test_three_symbol_separators_do_not_overrun_the_symbol_share() -> None:
    names = ("a", "b", "c")
    bodies = {name: "x" * 53 for name in names}
    symbols = [_symbol(f"src/{name}.py", name) for name in names]
    repo_map = _map(*(_file(symbol.path, symbol) for symbol in symbols))
    assembler = _assembler(reader=FakeReader(bodies))

    assembled = assembler.assemble(task=Task(goal="Use a b c"), repo_map=repo_map, symbols=symbols)

    assert assembled.manifest.segment_tokens["symbols"] <= assembler.budget.limit("symbols")
    assert len(assembled.manifest.included) == 2
    assert any(item.get("kind") == "symbol" and item.get("reason") == "budget" for item in assembled.manifest.dropped)


def test_a_tiny_symbol_budget_omits_every_symbol_without_splitting() -> None:
    reader = FakeReader({"big": BIG_BODY})
    repo_map = _map(_file("src/big.py", _symbol("src/big.py", "big")))
    assembler = _assembler(reader=reader)
    task = Task(goal="Use the helper")

    assembled = assembler.assemble(task=task, repo_map=repo_map, symbols=repo_map.symbols)

    assert "BIG-BODY-START" not in assembled.text
    assert any(item.get("kind") == "symbol" and item.get("reason") == "budget" for item in assembled.manifest.dropped)
    assert "CONTEXT IS PARTIAL" in assembled.text


def test_tool_output_is_elided_in_the_middle_with_a_visible_marker() -> None:
    assembler = _assembler()
    task = Task(goal="Inspect the logs")
    output = "HEAD\n" + "x" * 400 + "\nTAIL"

    assembled = assembler.assemble(task=task, tool_outputs=(output,))

    assert "[middle elided]" in assembled.text
    assert assembled.manifest.segment_tokens["tool_output"] <= assembler.budget.limit("tool_output")
    assert {"segment": "tool_output", "reason": "budget"} in assembled.manifest.dropped


def test_attempts_are_elided_in_the_middle_with_a_visible_marker() -> None:
    assembler = _assembler()
    task = Task(goal="Fix the failure")
    attempt = "FAILURE-HEAD\n" + "y" * 400 + "\nFAILURE-TAIL"

    assembled = assembler.assemble(task=task, attempts=(attempt,))

    assert "[middle elided]" in assembled.text
    assert assembled.manifest.segment_tokens["attempts"] <= assembler.budget.limit("attempts")
    assert {"segment": "attempts", "reason": "budget"} in assembled.manifest.dropped


def test_repository_content_is_labelled_as_untrusted_data() -> None:
    reader = FakeReader({"small": SMALL_BODY})
    repo_map = _map(_file("src/app.py", _symbol("src/app.py", "small")))
    assembler = _assembler(reader=reader)

    assembled = assembler.assemble(
        task=Task(goal="Use the helper"),
        repo_map=repo_map,
        symbols=repo_map.symbols,
    )

    assert "## Repository map (untrusted repository data)" in assembled.text
    assert "## Relevant symbols (untrusted repository data)" in assembled.text
    assert "[UNTRUSTED REPOSITORY DATA: path=src/app.py symbol=small]" in assembled.text
    assert "[END UNTRUSTED REPOSITORY DATA]" in assembled.text


def test_repo_map_truncation_is_recorded_and_visible() -> None:
    files = tuple(_file(f"src/f{index}.py", _symbol(f"src/f{index}.py", f"f{index}")) for index in range(20))
    repo_map = RepoMap(root=Path("/repo"), files=files)
    assembler = _assembler()

    assembled = assembler.assemble(task=Task(goal="Inspect the map"), repo_map=repo_map, symbols=())

    assert assembled.manifest.segment_tokens["repo_map"] <= assembler.budget.limit("repo_map")
    assert any(item.get("segment") == "repo_map" for item in assembled.manifest.dropped)
    assert assembled.manifest.partial is True
    assert "CONTEXT IS PARTIAL: some sections were truncated" in assembled.text


def test_the_target_symbol_wins_a_tight_budget() -> None:
    reader = FakeReader({"target": SMALL_BODY, "other": OTHER_BODY})
    target = _symbol("src/target.py", "target", signature="def target() -> None")
    other = _symbol("src/other.py", "other", signature="def other() -> None")
    repo_map = _map(_file("src/target.py", target), _file("src/other.py", other))
    assembler = _assembler(total=400, reader=reader)

    assembled = assembler.assemble(
        task=Task(goal="Use the target", target_paths=("src/target.py",)),
        repo_map=repo_map,
        symbols=(other, target),
    )

    included = [item["qualname"] for item in assembled.manifest.included]
    assert included == ["target"]


def test_rendering_is_deterministic() -> None:
    reader = FakeReader({"small": SMALL_BODY})
    repo_map = _map(_file("src/app.py", _symbol("src/app.py", "small")))
    assembler = _assembler(reader=reader)
    task = Task(goal="Use the helper", acceptance=("pytest",), constraints=("no new dependency",))

    first = assembler.assemble(task=task, repo_map=repo_map, symbols=repo_map.symbols, attempts=("try one",))
    second = assembler.assemble(task=task, repo_map=repo_map, symbols=repo_map.symbols, attempts=("try one",))

    assert first.text == second.text
    assert first.manifest == second.manifest


def test_the_manifest_round_trips_to_json() -> None:
    reader = FakeReader({"small": SMALL_BODY})
    repo_map = _map(_file("src/app.py", _symbol("src/app.py", "small")))
    assembled = _assembler(reader=reader).assemble(
        task=Task(goal="Use the helper"), repo_map=repo_map, symbols=repo_map.symbols
    )

    payload = json.loads(json.dumps(assembled.manifest.to_payload()))

    assert isinstance(assembled.manifest, ContextManifest)
    assert payload["included"][0]["qualname"] == "small"
    assert payload["segment_tokens"]["symbols"] > 0
    assert isinstance(payload["dropped"], list)
    assert payload["partial"] is False


def test_a_reader_decode_error_is_an_honest_drop() -> None:
    class DecodeErrorReader:
        def read(self, symbol: SymbolEntry) -> str:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    repo_map = _map(_file("src/app.py", _symbol("src/app.py", "small")))
    assembled = ContextAssembler(
        budget=ContextBudget.from_config(ContextConfig(total_tokens=1000)),
        body_reader=DecodeErrorReader(),
        token_counter=len,
    ).assemble(task=Task(goal="Use the helper"), repo_map=repo_map, symbols=repo_map.symbols)

    assert any(item.get("reason") == "unreadable: UnicodeDecodeError" for item in assembled.manifest.dropped)
    assert "CONTEXT IS PARTIAL" in assembled.text


def test_a_reader_edit_error_is_an_honest_drop() -> None:
    class EditErrorReader:
        def read(self, symbol: SymbolEntry) -> str:
            raise EditError("invalid_edit", "the body cannot be sliced")

    repo_map = _map(_file("src/app.py", _symbol("src/app.py", "small")))
    assembled = ContextAssembler(
        budget=ContextBudget.from_config(ContextConfig(total_tokens=1000)),
        body_reader=EditErrorReader(),
        token_counter=len,
    ).assemble(task=Task(goal="Use the helper"), repo_map=repo_map, symbols=repo_map.symbols)

    assert any(item.get("reason") == "unreadable: EditError" for item in assembled.manifest.dropped)


def test_a_missing_body_reader_is_an_honest_drop() -> None:
    repo_map = _map(_file("src/app.py", _symbol("src/app.py", "small")))

    assembled = _assembler(reader=None).assemble(
        task=Task(goal="Use the helper"), repo_map=repo_map, symbols=repo_map.symbols
    )

    assert "CONTEXT IS PARTIAL" in assembled.text
    assert any(item.get("reason") == "no_body_reader" for item in assembled.manifest.dropped)
    assert assembled.manifest.included == ()


def test_a_tiny_instructions_share_is_omitted_and_recorded() -> None:
    assembler = ContextAssembler(
        budget=ContextBudget.from_config(ContextConfig(total_tokens=100)),
        token_counter=len,
    )

    assembled = assembler.assemble(task=Task(goal="Do it"), instructions="x" * 200)

    assert assembled.manifest.segment_tokens["instructions"] <= assembler.budget.limit("instructions")
    assert {"segment": "instructions", "reason": "budget"} in assembled.manifest.dropped


def test_no_model_summarisation_is_made(monkeypatch: Any) -> None:
    calls: list[Any] = []

    def spy(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr("orchid_ai.llm_factory.build_chat_model", spy)
    reader = FakeReader({"small": SMALL_BODY})
    repo_map = _map(_file("src/app.py", _symbol("src/app.py", "small")))

    _assembler(reader=reader).assemble(task=Task(goal="Use the helper"), repo_map=repo_map, symbols=repo_map.symbols)

    assert calls == []
