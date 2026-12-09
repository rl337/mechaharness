"""Budget and provenance contracts for the existing compaction strategy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mechaharness.context_compaction import CompactionInput, DefaultStagedCompaction

_CASES = [
    json.loads(p.read_text())
    for p in sorted((Path(__file__).parent / "fixtures" / "context_compaction").glob("*.json"))
]
assert len(_CASES) >= 6
assert len({c["id"] for c in _CASES}) == len(_CASES)


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["id"])
def test_compaction_contract(case: dict) -> None:
    result = DefaultStagedCompaction().compact(CompactionInput.model_validate(case["inputs"]))
    observed = {
        "message_count": len(result.messages),
        "messages": result.messages,
        "delivered_chars": result.provenance["delivered_chars"],
        "deficit": bool(result.provenance["structured_deficits"]),
    }
    for key, expected in case["expect"].items():
        assert observed[key] == expected, f"{case['id']}: {key}"
    for message in result.messages:
        if message.get("role") == "tool":
            json.loads(message["content"])


@pytest.mark.parametrize("field", ["max_chars", "max_messages", "distill_max_chars"])
@pytest.mark.parametrize("value", [-1, True, 1.5])
def test_invalid_limits_fail_at_input_boundary(field: str, value: object) -> None:
    with pytest.raises(ValueError):
        CompactionInput.model_validate({field: value})


def test_output_does_not_alias_nested_input_content() -> None:
    inp = CompactionInput(messages=[{"role": "user", "content": {"nested": ["original"]}}])
    result = DefaultStagedCompaction().compact(inp)
    result.messages[0]["content"]["nested"].append("changed")
    assert inp.messages[0]["content"]["nested"] == ["original"]
