"""Scripted and model-backed implementers for the benchmark harness.

The recorded implementer is the offline gate: it returns one pre-written edit
per task and never calls a model. The model implementer is the measured run: it
builds only ``ORCHID_BENCHMARK_MODEL`` through the public LLM factory, sends the
task and the target file body, and requires one JSON edit object. Parsing stays
separate from transport so the gate can test it without a provider.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from orchid_coding.edit import (
    EditError,
    SymbolAnchor,
    SymbolEdit,
    SymbolKind,
    sha256_text,
)
from orchid_coding.edit.ir import EditOp
from orchid_coding.edit.registry import backend_for

__all__ = [
    "ENV_BENCHMARK_MODEL",
    "RECORDED_EDITS",
    "BenchmarkConfigurationError",
    "Implementer",
    "ImplementerError",
    "ModelImplementer",
    "RecordedEdit",
    "RecordedImplementer",
    "TaskRequest",
    "build_model_prompt",
    "extract_json_object",
    "parse_edit_payload",
]

ENV_BENCHMARK_MODEL = "ORCHID_BENCHMARK_MODEL"
_MODEL_TEMPERATURE = 0.0
_KINDS = frozenset({"module", "type", "function", "method"})
_OPS = frozenset({"replace", "insert_before", "insert_after", "delete", "append_module"})


class BenchmarkConfigurationError(RuntimeError):
    """The benchmark is asked to run a mode it is not configured for."""


class ImplementerError(RuntimeError):
    """One implementer attempt failed and the harness may retry it with feedback."""


@dataclass(frozen=True, slots=True)
class TaskRequest:
    """The only context an implementer receives for one attempt."""

    task_id: str
    fixture: str
    target_file: str
    target_symbol: str
    target_kind: SymbolKind
    task_text: str
    file_body: str
    feedback: str = ""


class Implementer(Protocol):
    """One edit per call; the harness owns retries, the applier and the sandbox."""

    name: str

    async def propose(self, request: TaskRequest) -> SymbolEdit: ...


@dataclass(frozen=True, slots=True)
class RecordedEdit:
    """A pre-written edit; ``content_hash`` is computed from the fixture body."""

    file: str
    symbol: str
    kind: SymbolKind
    op: EditOp
    new_text: str
    rationale: str = ""


RECORDED_EDITS: dict[str, RecordedEdit] = {
    "task_001": RecordedEdit(
        file="app.py",
        symbol="total",
        kind="function",
        op="replace",
        new_text=(
            "def total(items: list[LineItem]) -> int:\n"
            "    subtotal = sum(item.subtotal() for item in items)\n"
            "    return subtotal + subtotal // 10\n"
        ),
        rationale="Apply the service fee to the whole order.",
    ),
    "task_002": RecordedEdit(
        file="app.py",
        symbol="LineItem.subtotal",
        kind="method",
        op="insert_before",
        new_text=(
            "    def discounted(self, percent: int) -> int:\n"
            "        return self.subtotal() * (100 - percent) // 100\n"
            "\n"
        ),
        rationale="Add the discount method before the existing subtotal method.",
    ),
    "task_003": RecordedEdit(
        file="src/index.ts",
        symbol="return products.reduce((sum, product) => sum + subtotal(product), 0);",
        kind="function",
        op="replace",
        new_text=(
            "  return products.reduce((sum, product) => {\n"
            "    const capped = { ...product, quantity: Math.min(product.quantity, 10) };\n"
            "    return sum + subtotal(capped);\n"
            "  }, 0);\n"
        ),
        rationale="Cap each product's quantity before summing.",
    ),
    "task_004": RecordedEdit(
        file="go/main.go",
        symbol="return item.Price * item.Quantity",
        kind="function",
        op="replace",
        new_text=("\tif item.Quantity > 10 {\n\t\titem.Quantity = 10\n\t}\n\treturn item.Price * item.Quantity\n"),
        rationale="Cap the quantity before multiplying.",
    ),
    "task_005": RecordedEdit(
        file="scripts/build.sh",
        symbol="GO111MODULE=off go build -o ./benchmark-app ./go/main.go",
        kind="function",
        op="replace",
        new_text=('OUT="${OUT:-./benchmark-app}"\nGO111MODULE=off go build -trimpath -o "$OUT" ./go/main.go\n'),
        rationale="Honour OUT and record a trimpath build.",
    ),
    "task_006": RecordedEdit(
        file="app.py",
        symbol="format_total",
        kind="function",
        op="replace",
        new_text=(
            "def format_total(items: list[LineItem]) -> str:\n"
            "    cents = total(items)\n"
            '    return f"${cents // 100}.{cents % 100:02d}"\n'
        ),
        rationale="Render the total as dollars and cents.",
    ),
    "task_007": RecordedEdit(
        file="inventory.py",
        symbol="StockLedger.reserve",
        kind="method",
        op="replace",
        new_text=(
            "    def reserve(self, quantity: int) -> int:\n"
            "        self.reserved = min(self.on_hand, self.reserved + quantity)\n"
            "        return self.reserved\n"
        ),
        rationale="Cap the reservation at the stock on hand.",
    ),
    "task_008": RecordedEdit(
        file="inventory.py",
        symbol="StockLedger.release",
        kind="method",
        op="insert_before",
        new_text=(
            "    def commit(self, quantity: int) -> int:\n"
            "        shipped = min(quantity, self.reserved)\n"
            "        self.on_hand -= shipped\n"
            "        self.reserved -= shipped\n"
            "        return self.available()\n"
            "\n"
        ),
        rationale="Add the commit operation before release.",
    ),
    "task_009": RecordedEdit(
        file="inventory.py",
        symbol="StockLedger.available",
        kind="method",
        op="insert_after",
        new_text=("\n    def shortfall(self, target: int) -> int:\n        return max(0, target - self.available())\n"),
        rationale="Add the shortfall helper after available.",
    ),
    "task_010": RecordedEdit(
        file="inventory.py",
        symbol="StockLedger",
        kind="type",
        op="insert_before",
        new_text=("@dataclass(frozen=True)\nclass Requisition:\n    sku: str\n    quantity: int\n\n\n"),
        rationale="Add the frozen requisition value before the ledger.",
    ),
    "task_011": RecordedEdit(
        file="app.py",
        symbol="",
        kind="module",
        op="append_module",
        new_text=("def loyalty_points(items: list[LineItem]) -> int:\n    return total(items) // 100\n"),
        rationale="Append the loyalty-points helper.",
    ),
    "task_012": RecordedEdit(
        file="src/catalog.ts",
        symbol="stockValue",
        kind="function",
        op="replace",
        new_text=(
            "function stockValue(items: Sku[]): number { "
            "return Math.floor(items.reduce((sum, item) => sum + item.price * item.quantity, 0) * 1.1); }\n"
        ),
        rationale="Apply the service fee and floor the result.",
    ),
    "task_013": RecordedEdit(
        file="src/catalog.ts",
        symbol="capQuantity",
        kind="function",
        op="insert_before",
        new_text=(
            "function discountedValue(item: Sku, percent: number): number {\n"
            "  return Math.floor(item.price * item.quantity * (100 - percent) / 100);\n"
            "}\n"
            "\n"
        ),
        rationale="Add the discounted-value helper before capQuantity.",
    ),
    "task_014": RecordedEdit(
        file="src/catalog.ts",
        symbol="Catalog",
        kind="type",
        op="insert_before",
        new_text=(
            "class InventoryReport {\n"
            "  total: number;\n"
            "\n"
            "  constructor(total: number) {\n"
            "    this.total = total;\n"
            "  }\n"
            "\n"
            "  describe(): string {\n"
            "    return `inventory:${this.total}`;\n"
            "  }\n"
            "}\n"
            "\n"
        ),
        rationale="Add the inventory report before the catalog.",
    ),
    "task_015": RecordedEdit(
        file="src/catalog.ts",
        symbol="capQuantity",
        kind="function",
        op="replace",
        new_text=(
            "function capQuantity(item: Sku, limit: number): Sku { "
            "const capped = Math.min(item.quantity, limit, 10); "
            "return { ...item, quantity: capped }; }\n"
        ),
        rationale="Enforce both the caller limit and the hard cap.",
    ),
    "task_016": RecordedEdit(
        file="src/format.ts",
        symbol="",
        kind="module",
        op="append_module",
        new_text=(
            "\n"
            "function parseCents(value: string): number {\n"
            '  const normalized = value.replace("$", "");\n'
            '  const [whole, fraction = "0"] = normalized.split(".");\n'
            '  return Number(whole) * 100 + Number(fraction.padEnd(2, "0"));\n'
            "}\n"
        ),
        rationale="Append the formatted-cents parser.",
    ),
    "task_017": RecordedEdit(
        file="go/shipping.go",
        symbol="ShippingFee",
        kind="function",
        op="replace",
        new_text="func ShippingFee(units int) int { return min(units, 10) * 5 }\n",
        rationale="Cap the chargeable units at ten.",
    ),
    "task_018": RecordedEdit(
        file="go/shipping.go",
        symbol="RateCard",
        kind="type",
        op="insert_before",
        new_text=("type DiscountRule struct {\n\tPercent int\n}\n\n"),
        rationale="Add the discount rule before the rate card.",
    ),
    "task_019": RecordedEdit(
        file="go/shipping.go",
        symbol="",
        kind="module",
        op="append_module",
        new_text=("\nfunc TotalWithShipping(items []Item) int {\n\treturn Total(items) + ShippingFee(len(items))\n}\n"),
        rationale="Append the total-with-shipping helper.",
    ),
    "task_020": RecordedEdit(
        file="scripts/package.sh",
        symbol="GO111MODULE=off go build -o ./benchmark-package ./go/main.go",
        kind="function",
        op="replace",
        new_text=(
            'OUT="${OUT:-./benchmark-package}"\nGO111MODULE=off go build -ldflags="-s -w" -o "$OUT" ./go/main.go\n'
        ),
        rationale="Honour OUT and strip debug symbols in the package build.",
    ),
}


class RecordedImplementer:
    """Return the scripted edit for a task, with a fresh anchor hash."""

    name = "recorded"

    def __init__(self, records: Mapping[str, RecordedEdit] | None = None) -> None:
        self._records = dict(RECORDED_EDITS if records is None else records)

    @classmethod
    def recorded(cls) -> RecordedImplementer:
        return cls(RECORDED_EDITS)

    async def propose(self, request: TaskRequest) -> SymbolEdit:
        record = self._records.get(request.task_id)
        if record is None:
            raise ImplementerError(f"no recorded edit for task {request.task_id!r}")

        draft = SymbolEdit(
            SymbolAnchor(record.file, record.symbol, record.kind),
            record.op,
            record.new_text,
            record.rationale,
        )
        content_hash = ""
        if record.file == request.target_file:
            if record.new_text and record.new_text in request.file_body:
                # A failed check leaves the edit in place; re-check the same bytes instead of
                # resolving an anchor the first attempt already replaced.
                anchor = SymbolAnchor(
                    record.file,
                    "",
                    "module",
                    content_hash=sha256_text(request.file_body),
                )
                return SymbolEdit(anchor, "replace", request.file_body, "Recorded edit already applied.")
            try:
                backend = backend_for(record.file)
                anchor_text = backend.anchor_text(request.file_body, draft, record.file)
            except EditError as exc:
                raise ImplementerError(f"recorded anchor for {request.task_id!r} does not resolve: {exc}") from exc
            content_hash = sha256_text(anchor_text)

        anchor = SymbolAnchor(record.file, record.symbol, record.kind, content_hash=content_hash)
        return SymbolEdit(anchor, record.op, record.new_text, record.rationale)


class ModelImplementer:
    """Ask the configured benchmark model for one JSON edit object.

    The prompt carries the task and the target file body only. A provider is
    built at construction, inside the factory, so importing this module and
    running the recorded gate never touches a model.
    """

    name = "model"

    def __init__(self, model_name: str, *, model: Any | None = None) -> None:
        name = model_name.strip()
        if not name:
            raise BenchmarkConfigurationError("the benchmark model name is empty")
        self.model_name = name
        if model is None:
            from orchid_ai.llm_factory import build_chat_model

            model = build_chat_model(name, temperature=_MODEL_TEMPERATURE)
        self._model = model

    @classmethod
    def from_env(cls, *, model: Any | None = None) -> ModelImplementer:
        value = os.environ.get(ENV_BENCHMARK_MODEL, "").strip()
        if not value:
            raise BenchmarkConfigurationError(
                f"{ENV_BENCHMARK_MODEL} is not set; model mode needs one explicit benchmark model"
            )
        return cls(value, model=model)

    async def propose(self, request: TaskRequest) -> SymbolEdit:
        prompt = build_model_prompt(request)
        try:
            response = await self._model.ainvoke(prompt)
        except Exception as exc:  # A provider failure is one retryable attempt, not a harness crash.
            raise ImplementerError(f"model call failed: {type(exc).__name__}: {exc}") from exc
        payload = extract_json_object(_content_text(response))
        return parse_edit_payload(payload)


def build_model_prompt(request: TaskRequest) -> str:
    """Render the only context the model sees: task, target path and file body."""

    prompt = (
        "You are the benchmark implementer. Apply exactly one edit to the target file below.\n"
        "Return one JSON object and no prose. The object has these keys:\n"
        '  "file": the repository-relative target path,\n'
        '  "symbol": the anchor name, or a unique literal line for a text file,\n'
        '  "kind": "module" | "type" | "function" | "method",\n'
        '  "op": "replace" | "insert_before" | "insert_after" | "delete" | "append_module",\n'
        '  "new_text": the complete text to write,\n'
        '  "rationale": one short sentence.\n'
        'Optional keys: "occurrence" (1-based), "line_start", "line_end".\n'
        "Do not edit any other file; the anchor symbol and kind must match exactly.\n\n"
        f"TASK\n{request.task_text.strip()}\n\n"
        f"TARGET FILE\n{request.target_file}\n\n"
        f"ANCHOR SYMBOL\n{request.target_symbol}\n\n"
        f"ANCHOR KIND\n{request.target_kind}\n\n"
        f"FILE BODY\n{request.file_body}"
    )
    if request.feedback:
        prompt += f"\n\nPREVIOUS ATTEMPT FEEDBACK\n{request.feedback.strip()}\n"
    return prompt


def extract_json_object(text: str) -> dict[str, Any]:
    """Return the first JSON object in model text, including a fenced one."""

    if not isinstance(text, str) or not text.strip():
        raise ImplementerError("model output is empty; expected one JSON object")

    candidates: list[str] = []
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if fence is not None:
        candidates.append(fence.group(1).strip())
    candidates.append(text.strip())
    first, last = text.find("{"), text.rfind("}")
    if first >= 0 and last > first:
        candidates.append(text[first : last + 1])

    errors: list[str] = []
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except (json.JSONDecodeError, ValueError) as exc:
            errors.append(str(exc))
            continue
        if not isinstance(value, dict):
            raise ImplementerError(f"model output JSON is {type(value).__name__}, not an object")
        return value
    detail = errors[0] if errors else "no object found"
    raise ImplementerError(f"model output is not a JSON object: {detail}")


def parse_edit_payload(payload: Mapping[str, Any]) -> SymbolEdit:
    """Validate one decoded edit object and turn it into the shared IR."""

    if not isinstance(payload, Mapping):
        raise ImplementerError(f"model edit is {type(payload).__name__}, not an object")

    file = payload.get("file")
    if not isinstance(file, str) or not file.strip():
        raise ImplementerError('model edit needs a non-empty "file" string')
    symbol = payload.get("symbol", "")
    if not isinstance(symbol, str):
        raise ImplementerError('model edit "symbol" must be a string')
    kind = payload.get("kind")
    if not isinstance(kind, str) or kind not in _KINDS:
        raise ImplementerError(f'model edit "kind" must be one of {sorted(_KINDS)}')
    op = payload.get("op")
    if not isinstance(op, str) or op not in _OPS:
        raise ImplementerError(f'model edit "op" must be one of {sorted(_OPS)}')
    new_text = payload.get("new_text", "")
    if not isinstance(new_text, str):
        raise ImplementerError('model edit "new_text" must be a string')
    rationale = payload.get("rationale", "")
    if rationale is None:
        rationale = ""
    if not isinstance(rationale, str):
        raise ImplementerError('model edit "rationale" must be a string')
    content_hash = payload.get("content_hash", "")
    if content_hash is None:
        content_hash = ""
    if not isinstance(content_hash, str):
        raise ImplementerError('model edit "content_hash" must be a string')

    occurrence = payload.get("occurrence", 0)
    if occurrence is None:
        occurrence = 0
    if isinstance(occurrence, bool) or not isinstance(occurrence, int) or occurrence < 0:
        raise ImplementerError('model edit "occurrence" must be zero or a positive integer')

    anchor = SymbolAnchor(
        file=file.strip(),
        symbol=symbol,
        kind=kind,
        occurrence=occurrence,
        content_hash=content_hash.strip(),
        line_start=_optional_line(payload.get("line_start"), "line_start"),
        line_end=_optional_line(payload.get("line_end"), "line_end"),
    )
    return SymbolEdit(anchor=anchor, op=op, new_text=new_text, rationale=rationale)


def _optional_line(value: object, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ImplementerError(f'model edit "{label}" must be a positive 1-based line number')
    return value


def _content_text(response: object) -> str:
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        if parts:
            return "\n".join(parts)
    raise ImplementerError(f"model response content is {type(content).__name__}, not text")
