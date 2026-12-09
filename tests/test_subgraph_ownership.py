"""Observed child graphs never steal execution from their owning controller."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mechaharness.graph import ExecutionGraph, GraphNode
from tests.support.subgraph_ownership_cases import run_subgraph_case

_CASES = [
    json.loads(p.read_text())
    for p in sorted((Path(__file__).parent / "fixtures" / "subgraph_ownership").glob("*.json"))
]
assert len(_CASES) >= 5
assert len({c["id"] for c in _CASES}) == len(_CASES)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["id"])
async def test_subgraph_ownership(case: dict) -> None:
    observed = await run_subgraph_case(case)
    assert {key: observed[key] for key in case["expect"]} == case["expect"]


def test_explicit_subgraph_cannot_be_observational() -> None:
    with pytest.raises(ValueError, match="require executable children"):
        GraphNode(kind="subgraph", subgraph_mode="observe")


@pytest.mark.asyncio
async def test_graph_walk_preserves_observation_ownership_on_input() -> None:
    from datetime import datetime, timezone

    from pyiv.time import MockDateTimeService

    from mechaharness.cli_instrumentor import CliInstrumentor
    from mechaharness.cli_policy_verbs import GraphWalkCommand, GraphWalkVerb
    from mechaharness.inference.mock import MockInferenceStrategy

    runtime = CliInstrumentor(
        MockInferenceStrategy(),
        {},
        {},
        MockDateTimeService(datetime(2026, 1, 1, tzinfo=timezone.utc)),
    )
    child = ExecutionGraph(goal="do not execute")
    child.add_node(GraphNode(id="unknown", kind="recorded_only"))
    report = await GraphWalkVerb().run(
        GraphWalkCommand(
            nodes=[
                {
                    "id": "controller",
                    "kind": "controller",
                    "subgraph_mode": "observe",
                    "subgraph": child.checkpoint(),
                }
            ]
        ),
        runtime,
    )
    assert report["status"] == "ok" and report["effect_calls"] == 1
    assert "recorded_only" not in runtime.graph_walk_session["executor"].runners.kinds()
