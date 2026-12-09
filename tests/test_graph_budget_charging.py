"""Actual versus already debited attempt cost remains explicit and serializable."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mechaharness.budget import Budget, BudgetPolicy
from mechaharness.graph import ExecutionGraph, GraphNode, NodeStatus
from mechaharness.graph_executor import CallableGraphNodeRunner, NodeOutcome
from mechaharness.host_kit import host_graph_executor

_CASES = [
    json.loads(p.read_text())
    for p in sorted((Path(__file__).parent / "fixtures" / "graph_budget_charging").glob("*.json"))
]
assert len(_CASES) >= 6
assert len({c["id"] for c in _CASES}) == len(_CASES)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["id"])
async def test_graph_budget_charging(case: dict) -> None:
    calls = []

    async def attempt(node, context):
        spec = case["attempts"][len(calls)]
        calls.append(node.id)
        precharged = spec.get("precharged_cost_units")
        if precharged is not None:
            context.budget.charge(precharged, node_id=node.id)
        outcome = NodeOutcome(
            status=NodeStatus.FAILED if spec.get("fail") else NodeStatus.SUCCEEDED,
            cost_units=spec.get("cost_units"),
            precharged_cost_units=precharged,
        )
        restored = NodeOutcome.model_validate_json(outcome.model_dump_json())
        assert restored.precharged_cost_units == precharged
        return restored

    executor = host_graph_executor(runners=[CallableGraphNodeRunner(["metered"], attempt)])
    graph = ExecutionGraph(goal="metering")
    graph.add_node(
        GraphNode(
            id="work",
            kind="metered",
            max_attempts=len(case["attempts"]),
            payload={"cost_units": case["fallback"]},
        )
    )
    budget = Budget(BudgetPolicy.unlimited(), spent=case.get("initial_spend", 0))
    result = await executor.run(
        graph, budget_policy=budget.policy, budget=budget, run_id=case["id"], skip_linkage=True
    )
    assert result.status == "ok"
    assert budget.spent == case["expect"]["spent"]
    assert len(calls) == case["expect"]["calls"]
    # A completed checkpoint cannot charge the same components again.
    await executor.run(
        result.graph,
        budget_policy=budget.policy,
        budget=budget,
        run_id=case["id"],
        resume=True,
        skip_linkage=True,
    )
    assert budget.spent == case["expect"]["spent"]
    assert len(calls) == case["expect"]["calls"]


@pytest.mark.parametrize(
    "total,precharged",
    [
        (None, 0),
        (1, 2),
        (-1, None),
        (float("nan"), None),
        (float("inf"), None),
        (1, -1),
        (1, float("nan")),
        (1, float("inf")),
    ],
)
def test_invalid_precharged_cost(total: float | None, precharged: float | None) -> None:
    with pytest.raises(ValueError):
        NodeOutcome(cost_units=total, precharged_cost_units=precharged)


@pytest.mark.asyncio
async def test_unrequested_cancellation_does_not_run_successors_or_report_success() -> None:
    calls = []

    async def cancelled(node, context):
        calls.append(node.id)
        return NodeOutcome(status=NodeStatus.CANCELLED, cost_units=0, precharged_cost_units=0)

    executor = host_graph_executor(runners=[CallableGraphNodeRunner(["cancel"], cancelled)])
    graph = ExecutionGraph(goal="cancelled predecessor")
    graph.add_node(GraphNode(id="cancel", kind="cancel", max_attempts=1))
    graph.add_node(GraphNode(id="next", kind="cancel", depends_on=["cancel"]))
    result = await executor.run(graph, budget_policy=BudgetPolicy.unlimited(), skip_linkage=True)
    assert result.status == "failed"
    assert calls == ["cancel"]


@pytest.mark.asyncio
async def test_external_cancellation_preserves_committed_spending_without_fallback() -> None:
    import asyncio

    async def cancelled(node, context):
        context.budget.charge(0.5, node_id=node.id)
        raise asyncio.CancelledError()

    executor = host_graph_executor(runners=[CallableGraphNodeRunner(["cancel"], cancelled)])
    graph = ExecutionGraph(goal="external cancellation")
    graph.add_node(GraphNode(id="cancel", kind="cancel", payload={"cost_units": 9}))
    budget = Budget(BudgetPolicy.unlimited())
    with pytest.raises(asyncio.CancelledError):
        await executor.run(graph, budget_policy=budget.policy, budget=budget, skip_linkage=True)
    assert budget.spent == 0.5
    assert len(budget.charges) == 1
