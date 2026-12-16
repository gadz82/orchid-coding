"""Typed judge adapter implementing the public ``OrchidDecisionModel`` contract.

The adapter owns label validation, confidence/refusal normalisation and typed
provider errors; the actual judge call is injected (a callable or another
decision model) so tests use deterministic fakes and no provider is imported.
"""

from __future__ import annotations

import asyncio
import inspect
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from orchid_ai import (
    OrchidDecisionAnswer,
    OrchidDecisionError,
    OrchidDecisionModel,
    OrchidDecisionQuestion,
    OrchidDecisionResult,
    OrchidDecisionState,
)

__all__ = [
    "COUNCIL_LABEL_PATTERN",
    "JudgeDecisionModel",
    "JudgeRequest",
    "JudgeVerdict",
    "validate_council_labels",
]

COUNCIL_LABEL_PATTERN = re.compile(r"^(?:no_valid|proposal_[0-9]+)$")


@dataclass(frozen=True, slots=True)
class JudgeRequest:
    """Bounded input passed to the injected judge seam."""

    state: OrchidDecisionState
    labels: tuple[str, ...]
    question: OrchidDecisionQuestion
    timeout: float | None = None


@dataclass(frozen=True, slots=True)
class JudgeVerdict:
    """Normalised judge answer returned by an injected callable."""

    label: str
    confidence: float = 0.0
    rationale: str = ""
    provider: str = ""
    model: str = ""
    usage: Mapping[str, int] = field(default_factory=dict)
    latency_ms: float = 0.0
    probabilities: Mapping[str, float] = field(default_factory=dict)
    refusal: str | None = None


def validate_council_labels(labels: Sequence[str]) -> tuple[str, ...]:
    """Validate the council proposal/no_valid label vocabulary."""

    if isinstance(labels, (str, bytes, bytearray)) or not isinstance(labels, Sequence):
        raise ValueError("council labels must be a sequence of strings")  # noqa: TRY004 - public validation
    materialised = tuple(labels)
    if len(materialised) < 2:
        raise ValueError("council labels require at least two entries")
    if len(set(materialised)) != len(materialised):
        raise ValueError("council labels must be unique")
    for label in materialised:
        if not isinstance(label, str) or not COUNCIL_LABEL_PATTERN.fullmatch(label):
            raise ValueError(f"invalid council label {label!r}; expected 'proposal_<index>' or 'no_valid'")
    if "no_valid" not in materialised:
        raise ValueError("council labels must include 'no_valid'")
    return materialised


def _bounded_text(value: Any, limit: int = 300) -> str:
    text = "" if value is None else str(value)
    return text[:limit]


def _confidence(value: Any, *, provider: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OrchidDecisionError(
            "council judge confidence must be a number",
            code="invalid_response",
            provider=provider,
            retryable=False,
        )
    try:
        number = float(value)
    except (OverflowError, ValueError, TypeError) as exc:
        raise OrchidDecisionError(
            "council judge confidence must be finite and within [0, 1]",
            code="invalid_response",
            provider=provider,
            retryable=False,
        ) from exc
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise OrchidDecisionError(
            "council judge confidence must be finite and within [0, 1]",
            code="invalid_response",
            provider=provider,
            retryable=False,
        )
    return number


def _usage(value: Any, *, provider: str) -> dict[str, int]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise OrchidDecisionError(
            "council judge usage must be a mapping",
            code="invalid_response",
            provider=provider,
            retryable=False,
        )
    if any(not isinstance(key, str) for key in value):
        raise OrchidDecisionError(
            "council judge usage keys must be strings",
            code="invalid_response",
            provider=provider,
            retryable=False,
        )
    result: dict[str, int] = {}
    for key in sorted(value)[:16]:
        item = value[key]
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise OrchidDecisionError(
                f"council judge usage[{key!r}] must be a non-negative integer",
                code="invalid_response",
                provider=provider,
                retryable=False,
            )
        result[_bounded_text(key, 48)] = min(item, 1_000_000_000_000)
    return result


def _latency(value: Any, *, provider: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OrchidDecisionError(
            "council judge latency_ms must be a number",
            code="invalid_response",
            provider=provider,
            retryable=False,
        )
    try:
        number = float(value)
    except (OverflowError, ValueError, TypeError) as exc:
        raise OrchidDecisionError(
            "council judge latency_ms must be finite and non-negative",
            code="invalid_response",
            provider=provider,
            retryable=False,
        ) from exc
    if not math.isfinite(number) or number < 0:
        raise OrchidDecisionError(
            "council judge latency_ms must be finite and non-negative",
            code="invalid_response",
            provider=provider,
            retryable=False,
        )
    return number


def _probabilities(value: Any, labels: tuple[str, ...], *, provider: str) -> dict[str, float]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise OrchidDecisionError(
            "council judge probabilities must be a mapping",
            code="invalid_response",
            provider=provider,
            retryable=False,
        )
    result: dict[str, float] = {}
    for label, probability in value.items():
        if label not in labels:
            raise OrchidDecisionError(
                "council judge probabilities contain an unknown label",
                code="invalid_response",
                provider=provider,
                retryable=False,
            )
        result[label] = _confidence(probability, provider=provider)
    return result


# ORCHID-MEM: 01a28029-6183-7970-9459-5fe9b8e9cacc — Council JudgeDecisionModel adapter with typed choice answers, label validation and injected judge seam.
class JudgeDecisionModel(OrchidDecisionModel):
    """Adapter from an injected judge callable/model to a choice decision.

    The pipeline decision job asks for one choice among the proposal labels and
    ``no_valid``. Callable verdicts, mappings, plain labels and already-built
    ``OrchidDecisionResult`` values are normalised; invalid labels/answers,
    refusals, timeouts and provider failures surface as typed
    :class:`OrchidDecisionError` values (or a refusal answer), letting the
    pipeline apply its ``no_valid`` fallback.
    """

    def __init__(
        self,
        judge: Callable[[JudgeRequest], Any] | OrchidDecisionModel | Any,
        *,
        labels: Sequence[str] | None = None,
        provider: str = "council_judge",
        model: str = "council_judge",
        timeout: float | None = None,
    ) -> None:
        if judge is None:
            raise TypeError("judge must be a callable or decision model")
        if not callable(judge) and not callable(getattr(judge, "decide", None)):
            raise TypeError("judge must be a callable or decision model")
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError("judge provider must be non-empty")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("judge model must be non-empty")
        timeout_value: float | None = None
        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise ValueError("judge timeout must be a positive finite number or None")
            try:
                timeout_value = float(timeout)
            except OverflowError as exc:
                raise ValueError("judge timeout must be a positive finite number or None") from exc
            if not math.isfinite(timeout_value) or timeout_value <= 0:
                raise ValueError("judge timeout must be a positive finite number or None")
        self._judge = judge
        self._labels = validate_council_labels(labels) if labels is not None else None
        self._provider = provider.strip()
        self._model = model.strip()
        self._timeout = timeout_value

    @property
    def labels(self) -> tuple[str, ...] | None:
        return self._labels

    async def decide(
        self,
        state: OrchidDecisionState,
        questions: Sequence[OrchidDecisionQuestion],
        *,
        timeout: float | None = None,
    ) -> OrchidDecisionResult:
        if not isinstance(state, OrchidDecisionState):
            raise TypeError("state must be an OrchidDecisionState")
        materialised = tuple(questions)
        if not materialised:
            raise ValueError("a decision request requires at least one question")
        question = next((item for item in materialised if item.name == "decision"), materialised[0])
        if question.kind != "choice":
            raise OrchidDecisionError(
                "council judge requires a choice question",
                code="invalid_response",
                provider=self._provider,
                retryable=False,
            )
        try:
            labels = self._labels or validate_council_labels(question.options)
        except ValueError as exc:
            raise OrchidDecisionError(
                "council judge question has invalid labels",
                code="invalid_response",
                provider=self._provider,
                retryable=False,
            ) from exc
        if question.options and tuple(question.options) != labels:
            raise OrchidDecisionError(
                "council judge question options do not match the configured labels",
                code="invalid_response",
                provider=self._provider,
                retryable=False,
            )
        decision_question = OrchidDecisionQuestion(
            name="decision",
            kind="choice",
            instructions=question.instructions or "Choose one council outcome label.",
            options=labels,
        )
        effective_timeout = timeout if timeout is not None else self._timeout
        request = JudgeRequest(
            state=state,
            labels=labels,
            question=decision_question,
            timeout=effective_timeout,
        )

        if callable(getattr(self._judge, "decide", None)) and not callable(self._judge):
            return await self._decide_with_model(
                self._judge,
                state,
                decision_question,
                labels=labels,
                timeout=effective_timeout,
            )
        return await self._decide_with_callable(request, labels=labels)

    async def _decide_with_model(
        self,
        model: OrchidDecisionModel,
        state: OrchidDecisionState,
        question: OrchidDecisionQuestion,
        *,
        labels: tuple[str, ...],
        timeout: float | None,
    ) -> OrchidDecisionResult:
        started = time.perf_counter()
        try:
            result = model.decide(state, [question], timeout=timeout)
            if inspect.isawaitable(result):
                result = await result
        except asyncio.CancelledError:
            raise
        except OrchidDecisionError:
            raise
        except TimeoutError as exc:
            raise OrchidDecisionError(
                "council judge timed out",
                code="timeout",
                provider=self._provider,
                retryable=True,
            ) from exc
        except Exception as exc:
            raise OrchidDecisionError(
                "council judge failed",
                code="provider_unavailable",
                provider=self._provider,
                retryable=False,
            ) from exc
        return self._normalize_model_result(
            result,
            labels=labels,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
        )

    def _normalize_model_result(
        self,
        result: Any,
        *,
        labels: tuple[str, ...],
        elapsed_ms: float,
    ) -> OrchidDecisionResult:
        if not isinstance(result, OrchidDecisionResult):
            raise OrchidDecisionError(
                "council judge returned an invalid result",
                code="invalid_response",
                provider=self._provider,
                retryable=False,
            )
        provider = result.provider if isinstance(result.provider, str) and result.provider else self._provider
        model = result.model if isinstance(result.model, str) and result.model else self._model
        usage = _usage(result.usage, provider=provider)
        latency = _latency(result.latency_ms, provider=provider)
        if latency <= 0:
            latency = elapsed_ms
        answer = result.answers.get("decision")
        if answer is None and len(result.answers) == 1:
            answer = next(iter(result.answers.values()))
        if answer is None:
            raise OrchidDecisionError(
                "council judge returned no decision answer",
                code="invalid_response",
                provider=provider,
                retryable=False,
            )
        if answer.kind != "choice":
            raise OrchidDecisionError(
                "council judge answer must be a choice",
                code="invalid_response",
                provider=provider,
                retryable=False,
            )
        if answer.refusal is not None:
            probabilities = _probabilities(answer.probabilities, labels, provider=provider)
            return self._refusal_result(
                answer.refusal,
                _confidence(answer.confidence, provider=provider),
                provider=provider,
                model=model,
                latency_ms=latency,
                usage=usage,
                probabilities=probabilities,
            )
        return self._choice_result(
            answer.value,
            _confidence(answer.confidence, provider=provider),
            labels=labels,
            provider=provider,
            model=model,
            latency_ms=latency,
            usage=usage,
            probabilities=_probabilities(answer.probabilities, labels, provider=provider),
        )

    async def _decide_with_callable(
        self,
        request: JudgeRequest,
        *,
        labels: tuple[str, ...],
    ) -> OrchidDecisionResult:
        started = time.perf_counter()
        try:
            verdict = self._judge(request)
            if inspect.isawaitable(verdict):
                verdict = await verdict
        except asyncio.CancelledError:
            raise
        except OrchidDecisionError:
            raise
        except TimeoutError as exc:
            raise OrchidDecisionError(
                "council judge timed out",
                code="timeout",
                provider=self._provider,
                retryable=True,
            ) from exc
        except Exception as exc:
            raise OrchidDecisionError(
                "council judge failed",
                code="provider_unavailable",
                provider=self._provider,
                retryable=False,
            ) from exc
        elapsed = (time.perf_counter() - started) * 1000.0
        if isinstance(verdict, JudgeVerdict):
            provider = verdict.provider or self._provider
            model = verdict.model or self._model
            usage = _usage(verdict.usage, provider=provider)
            latency = _latency(verdict.latency_ms, provider=provider)
            if latency <= 0:
                latency = elapsed
            probabilities = _probabilities(verdict.probabilities, labels, provider=provider)
            if verdict.refusal is not None:
                return self._refusal_result(
                    str(verdict.refusal),
                    _confidence(verdict.confidence, provider=provider),
                    provider=provider,
                    model=model,
                    latency_ms=latency,
                    usage=usage,
                    probabilities=probabilities,
                )
            confidence = _confidence(verdict.confidence, provider=provider)
            return self._choice_result(
                verdict.label,
                confidence,
                labels=labels,
                provider=provider,
                model=model,
                latency_ms=latency,
                usage=usage,
                probabilities=probabilities,
            )
        if isinstance(verdict, Mapping):
            provider = (
                verdict.get("provider")
                if isinstance(verdict.get("provider"), str) and verdict.get("provider")
                else self._provider
            )
            model = (
                verdict.get("model") if isinstance(verdict.get("model"), str) and verdict.get("model") else self._model
            )
            usage = _usage(verdict.get("usage"), provider=provider)
            latency = _latency(verdict.get("latency_ms", 0.0), provider=provider)
            if latency <= 0:
                latency = elapsed
            confidence = _confidence(verdict.get("confidence", 0.0), provider=provider)
            probabilities = _probabilities(verdict.get("probabilities"), labels, provider=provider)
            if verdict.get("refusal") is not None:
                return self._refusal_result(
                    str(verdict.get("refusal")),
                    confidence,
                    provider=provider,
                    model=model,
                    latency_ms=latency,
                    usage=usage,
                    probabilities=probabilities,
                )
            return self._choice_result(
                verdict.get("label"),
                confidence,
                labels=labels,
                provider=provider,
                model=model,
                latency_ms=latency,
                usage=usage,
                probabilities=probabilities,
            )
        if isinstance(verdict, str):
            return self._choice_result(
                verdict,
                1.0,
                labels=labels,
                provider=self._provider,
                model=self._model,
                latency_ms=elapsed,
                usage={},
                probabilities={},
            )
        if isinstance(verdict, OrchidDecisionResult):
            return self._normalize_model_result(verdict, labels=labels, elapsed_ms=elapsed)
        raise OrchidDecisionError(
            "council judge returned an unsupported result",
            code="invalid_response",
            provider=self._provider,
            retryable=False,
        )

    def _choice_result(
        self,
        label: Any,
        confidence: float,
        *,
        labels: tuple[str, ...],
        provider: str,
        model: str,
        latency_ms: float,
        usage: Mapping[str, int],
        probabilities: Mapping[str, float],
    ) -> OrchidDecisionResult:
        if not isinstance(label, str) or label not in labels:
            raise OrchidDecisionError(
                "council judge chose an undeclared label",
                code="invalid_response",
                provider=provider,
                retryable=False,
            )
        answer = OrchidDecisionAnswer(
            name="decision",
            kind="choice",
            value=label,
            confidence=confidence,
            probabilities=dict(probabilities),
        )
        return OrchidDecisionResult(
            answers={"decision": answer},
            provider=provider,
            model=model,
            latency_ms=max(0.0, float(latency_ms)),
            usage=dict(usage),
        )

    def _refusal_result(
        self,
        refusal: str,
        confidence: float,
        *,
        provider: str,
        model: str,
        latency_ms: float,
        usage: Mapping[str, int],
        probabilities: Mapping[str, float] | None = None,
    ) -> OrchidDecisionResult:
        answer = OrchidDecisionAnswer(
            name="decision",
            kind="choice",
            value=None,
            confidence=confidence,
            probabilities=dict(probabilities or {}),
            refusal=_bounded_text(refusal, 300) or "refused",
        )
        return OrchidDecisionResult(
            answers={"decision": answer},
            provider=provider,
            model=model,
            latency_ms=max(0.0, float(latency_ms)),
            usage=dict(usage),
        )
