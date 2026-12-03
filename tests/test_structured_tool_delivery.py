"""Schema-aware tool delivery and compaction distill."""

from __future__ import annotations

import json

from mechaharness.context_compaction import CompactionInput, DefaultStagedCompaction
from mechaharness.structured_tool_delivery import deliver_structured_tool_content


def test_delivery_discloses_broken_json_prefix() -> None:
    report = deliver_structured_tool_content(
        {"early": 1, "late": {"id": "culprit"}},
        required_fields=["late"],
        max_chars=20,
    )
    assert report["deficit"] is True
    assert report["payload_valid"] is False
    assert report["silent_truncate"] is False


def test_compaction_uses_structured_delivery_for_tool_role() -> None:
    payload = {"early": "x" * 50, "late": 2}
    result = DefaultStagedCompaction().compact(
        CompactionInput(
            messages=[
                {
                    "role": "tool",
                    "content": json.dumps(payload, separators=(",", ":")),
                    "tool_call_id": "t1",
                }
            ],
            required_fields=["late"],
            distill_max_chars=30,
        )
    )
    assert "structured_deficit" in result.discarded_classes
    assert result.provenance["structured_deficits"]
