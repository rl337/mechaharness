"""Paired acceptance exercises memory bytes, independently of scoring labels."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mechaharness.decision_memory import DecisionMemoryParams, evaluate_decision_memory
from tests.support.decision_memory_cases import run_memory_case

_ROOT = Path(__file__).parent / "fixtures" / "decision_memory"
_CASES = [json.loads(path.read_text()) for path in sorted(_ROOT.glob("*.json"))]
assert len(_CASES) >= 10
assert len({case["id"] for case in _CASES}) == len(_CASES)


@pytest.mark.parametrize("case", _CASES, ids=lambda case: case["id"])
def test_decision_memory(case: dict) -> None:
    run_memory_case(case)


@pytest.mark.parametrize(
    "mutation",
    [
        "empty",
        "incomplete",
        "duplicate",
        "same_fact",
        "same_action",
        "different_history",
        "label_mismatch",
    ],
)
def test_invalid_counterfactual_contract(mutation: str) -> None:
    params = json.loads((_ROOT / "preserved.json").read_text())["inputs"]
    pair = params["pairs"][0]
    if mutation == "empty":
        params["pairs"] = []
    elif mutation == "incomplete":
        pair["members"].pop()
    elif mutation == "duplicate":
        params["pairs"].append(pair)
    elif mutation == "same_fact":
        pair["members"][1]["expected_value"] = "matched"
    elif mutation == "same_action":
        pair["members"][1]["expected_action"] = "continue"
    elif mutation == "different_history":
        pair["members"][1]["messages"][-1]["content"] = "other observation"
    else:
        pair["members"][0]["expected_value"] = "unknown"
    with pytest.raises(ValueError):
        evaluate_decision_memory(DecisionMemoryParams.model_validate(params))
