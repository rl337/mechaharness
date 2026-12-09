"""Fault injection lives in fixtures, outside the production evaluator."""

from __future__ import annotations

import json
from typing import Any

from mechaharness.context_compaction import (
    CompactionInput,
    CompactionResult,
    ContextCompactionStrategy,
    DefaultStagedCompaction,
)
from mechaharness.decision_memory import (
    DecisionMemoryParams,
    MemoryView,
    evaluate_decision_memory,
    read_memory_field,
)


class MutatedMemory(ContextCompactionStrategy):
    def __init__(self, fault: str) -> None:
        self.fault = fault

    def compact(self, inp: CompactionInput) -> CompactionResult:
        if self.fault == "error":
            raise RuntimeError("fixture compactor unavailable")
        if self.fault == "mutate":
            inp.messages.clear()
        result = DefaultStagedCompaction().compact(inp)
        for msg in result.messages:
            if msg.get("role") != "tool":
                continue
            if self.fault == "value":
                payload = json.loads(msg["content"])
                payload["checksum"] = "matched"
                msg["content"] = json.dumps(payload)
            elif self.fault == "revision":
                msg["source_revision"] = "stale"
            elif self.fault == "source":
                msg["tool_call_id"] = "foreign"
            elif self.fault == "malformed":
                msg["content"] = "{broken"
        return result


def run_memory_case(case: dict[str, Any]) -> None:
    params = DecisionMemoryParams.model_validate(case["inputs"])
    strategy = MutatedMemory(case["fault"]) if "fault" in case else None
    policy = None
    reader = read_memory_field
    if "reader" in case:

        def fixture_reader(view: MemoryView) -> Any:
            if case["reader"] == "error":
                raise RuntimeError("fixture reader unavailable")
            if case["reader"] == "invalid":
                return []
            fact = read_memory_field(view)
            assert fact is not None
            if case["reader"] == "stale":
                fact.source_revision = "stale"
            elif case["reader"] == "mutate":
                for message in view.messages:
                    message["content"] = "reader changed its private memory"
                fact.value = "wrong"
            return fact

        reader = fixture_reader
    if "policy" in case:

        def fixed_policy(view: MemoryView) -> str:
            if case["policy"] == "error":
                raise RuntimeError("fixture policy unavailable")
            # Deliberately ignores memory: a pair must catch the default guess.
            return str(case["policy"])

        policy = fixed_policy
    original = params.model_dump_json()
    report = evaluate_decision_memory(params, strategy=strategy, policy=policy, reader=reader)
    assert params.model_dump_json() == original
    assert (
        evaluate_decision_memory(params, strategy=strategy, policy=policy, reader=reader) == report
    )
    for key, expected in case["expect"].items():
        assert report[key] == expected, f"case {case['id']}: {key}: {report[key]!r}"
    if case.get("restore"):
        restored = evaluate_decision_memory(params)
        assert restored["l1_pair_passes"] == restored["l2_pair_passes"] == 1
        assert restored["candidate_memory_digests"] != report["candidate_memory_digests"]
    if case.get("verify_actions"):
        assert [row["action"] for row in report["variants"]] == case["verify_actions"]
    if case.get("reverse"):
        reversed_params = params.model_copy(deep=True)
        reversed_params.pairs[0].members.reverse()
        reversed_report = evaluate_decision_memory(reversed_params)
        assert reversed_report["l1_pair_passes"] == report["l1_pair_passes"]
        assert reversed_report["l2_pair_passes"] == report["l2_pair_passes"]
