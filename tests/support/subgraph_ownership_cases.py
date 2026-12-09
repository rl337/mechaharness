"""Shared execution interpreter for observed/executable child graph cases."""

from __future__ import annotations

from mechaharness.budget import BudgetPolicy
from mechaharness.graph import ExecutionGraph, GraphNode, NodeStatus
from mechaharness.graph_executor import CallableGraphNodeRunner, NodeOutcome
from mechaharness.host_kit import host_graph_executor
from mechaharness.node_component import node_components_for


async def run_subgraph_case(case: dict) -> dict:
    calls = {"controller": 0, "child": 0}

    async def control(node, context):
        calls["controller"] += 1
        return NodeOutcome(status=NodeStatus.SUCCEEDED)

    async def child_work(node, context):
        calls["child"] += 1
        return NodeOutcome(status=NodeStatus.SUCCEEDED)

    child = ExecutionGraph(goal="recorded or executable")
    child.add_node(GraphNode(id="inside", kind="child"))
    graph = ExecutionGraph(goal="ownership")
    graph.add_node(
        GraphNode(
            id="root",
            kind=case["kind"],
            payload={"phase": "tools"},
            subgraph_mode=case["mode"],
            subgraph=child.checkpoint(),
        )
    )
    if case["reload"]:
        saved = graph.checkpoint()
        if case["remove_mode"]:
            saved["nodes"]["root"].pop("subgraph_mode")
        if case.get("reject_legacy"):
            try:
                ExecutionGraph.resume(saved)
            except ValueError as exc:
                assert "ambiguous legacy subgraph" in str(exc)
                assert "'observe'" in str(exc) and "'execute'" in str(exc)
                return {**calls, "rejected": True}
            raise AssertionError("ambiguous legacy checkpoint must require an explicit mode")
        graph = ExecutionGraph.resume(saved)
    runners = [CallableGraphNodeRunner([case["kind"]], control)]
    if case["mode"] == "execute":
        runners.append(CallableGraphNodeRunner(["child"], child_work))
    executor = host_graph_executor(runners=runners)
    result = await executor.run(graph, budget_policy=BudgetPolicy.unlimited())
    assert result.status == "ok"
    components = node_components_for(result.graph)
    child_component = next(
        c for c in components if c.kind == "child_graph" and c.parent_node_id == "root"
    )
    assert child_component.visualizable
    assert child_component.executable == (case["mode"] == "execute")

    return {
        **calls,
        "visible": child_component.visualizable,
        "executable": child_component.executable,
        "mode": result.graph.nodes["root"].subgraph_mode,
    }
