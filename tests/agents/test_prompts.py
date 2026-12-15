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
