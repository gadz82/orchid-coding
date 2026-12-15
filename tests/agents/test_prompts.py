"""Implementer response parsing: edits plus optional memory proposals."""

from __future__ import annotations

import json

import pytest

from orchid_coding.agents.prompts import (
    PromptParseError,
    parse_implementer_response,
    parse_implementer_result,
)


def _edit() -> dict:
    return {
        "anchor": {
            "file": "src/app.py",
            "symbol": "build",
            "kind": "function",
            "occurrence": 0,
            "content_hash": "",
        },
        "op": "replace",
        "new_text": "def build():\n    return 1\n",
        "rationale": "test",
    }


def test_implementer_result_parses_optional_memory_proposals() -> None:
    payload = {
        "edits": [_edit()],
        "memory_proposals": [
            {
                "kind": "convention",
                "statement": "Tests run with pytest -q.",
                "evidence": [{"kind": "path", "value": "Makefile"}],
                "source_scope": "run",
                "proposed_scope": "tenant",
                "confidence": 0.9,
            }
        ],
    }

    parsed = parse_implementer_result(json.dumps(payload))

    assert len(parsed.edits) == 1
    assert len(parsed.memory_proposals) == 1
    assert parsed.memory_proposals[0].statement == "Tests run with pytest -q."
    assert parse_implementer_response(json.dumps(payload)) == parsed.edits


def test_a_malformed_memory_proposal_is_a_typed_parse_error() -> None:
    payload = {"edits": [_edit()], "memory_proposals": [{"kind": "convention", "statement": "no evidence"}]}

    with pytest.raises(PromptParseError) as caught:
        parse_implementer_result(json.dumps(payload))

    assert caught.value.code == "invalid_memory_proposal"


def test_memory_proposals_must_be_an_array() -> None:
    with pytest.raises(PromptParseError) as caught:
        parse_implementer_result(json.dumps({"edits": [_edit()], "memory_proposals": {"bad": True}}))

    assert caught.value.code == "invalid_memory_proposal"


def test_memory_proposals_enforce_size_count_and_strict_keys() -> None:
    def with_proposals(proposals: list[dict]) -> str:
        return json.dumps({"edits": [_edit()], "memory_proposals": proposals})

    proposal = {
        "kind": "convention",
        "statement": "Keep tests deterministic.",
        "evidence": [{"kind": "path", "value": "Makefile"}],
        "source_scope": "run",
        "proposed_scope": "tenant",
        "confidence": 0.9,
    }
    for bad in (
        [proposal] * 4,
        [{**proposal, "statement": "x" * 1001}],
        [{**proposal, "evidence": [{"kind": "path", "value": "x" * 301}]}],
        [{**proposal, "extra": True}],
    ):
        with pytest.raises(PromptParseError) as caught:
            parse_implementer_result(with_proposals(bad))
        assert caught.value.code == "invalid_memory_proposal"


def test_context_write_is_accepted_without_edits_and_bounded() -> None:
    payload = {
        "edits": [],
        "context_write": {"path": "AGENTS.md", "content": "Run pytest before committing."},
    }

    parsed = parse_implementer_result(json.dumps(payload))

    assert parsed.edits == ()
    assert parsed.context_write is not None
    assert parsed.context_write.path == "AGENTS.md"
    assert parsed.context_write.content == "Run pytest before committing."
    for bad in (
        {"path": "AGENTS.md", "content": "x" * 20001},
        {"path": "AGENTS.md", "content": ""},
        {"path": "", "content": "content"},
        {"path": "AGENTS.md", "content": "ok", "extra": True},
    ):
        with pytest.raises(PromptParseError) as caught:
            parse_implementer_result(json.dumps({"edits": [], "context_write": bad}))
        assert caught.value.code == "invalid_context_write"
