"""Public CLI runtime ownership regressions with deliberately distinct host services."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pyiv.files import MemoryFilesystem
from pyiv.process import MemoryEnvironment
from pyiv.time import MockDateTimeService

from mechaharness.budget import BudgetPolicy
from mechaharness.capability_envelope import CapabilityEnvelope
from mechaharness.cli_commands import RunRecipeCommand, ToolLoopCommand
from mechaharness.cli_instrumentor import CliInstrumentor
from mechaharness.cli_policy_verbs import GraphWalkCommand, GraphWalkVerb
from mechaharness.cli_recipe_adapter import ConversationalToolLoopRecipeAdapter
from mechaharness.core.access import AccessPolicy, FsRead, InMemoryAccessControl
from mechaharness.core.events import InMemoryEventLog
from mechaharness.core.types import ChatMessage, Role, ToolCall
from mechaharness.tools.base import Tool, ToolRegistry
from tests.fakes import ScriptedInference


async def run_runtime_case(case: dict[str, Any]) -> dict[str, Any]:
    calls: list[str] = []
    tools = ToolRegistry()

    def lookup(value: str = "") -> str:
        calls.append(value)
        if case.get("tool_error"):
            raise RuntimeError("fixture tool failed")
        return "evidence:" + value

    tools.register(Tool("lookup", lookup, grants=[FsRead]))
    log = InMemoryEventLog()
    access = InMemoryAccessControl(
        log,
        AccessPolicy(
            grants=["core:graph.execute"] if case.get("deny") else [FsRead, "core:graph.execute"]
        ),
    )
    responses = [
        ChatMessage(
            role=Role.ASSISTANT,
            tool_calls=[
                ToolCall(
                    id=f"call-{i + 1}",
                    name=case.get("tool_name", "lookup"),
                    arguments={"value": object() if case.get("parse_error") else "original"},
                )
                for i in range(case.get("tool_calls", 1))
            ],
        ),
        ChatMessage(role=Role.ASSISTANT, content=case.get("final_text", "done")),
    ]
    inference = ScriptedInference(responses)
    envelope = CapabilityEnvelope.from_grants(
        [FsRead, "core:graph.execute"],
        expires_at=case.get("expires_at")
        or ("2000-01-01T00:00:00Z" if case.get("expired") else "2099-01-01T00:00:00Z"),
    )
    environment_keys: list[str] = []

    class RecordingEnvironment(MemoryEnvironment):
        def get(self, key, default=None):
            environment_keys.append(key)
            return super().get(key, default)

    kwargs: dict[str, Any] = {}
    if case.get("environment"):
        kwargs["environment"] = RecordingEnvironment(
            {"MECHA_INFERENCE_TIMEOUT_SECONDS": "7", "MECHA_INFERENCE_PROGRESS_TICK_SECONDS": "1"}
        )
    if case.get("filesystem"):
        kwargs["filesystem"] = MemoryFilesystem()
    runtime = CliInstrumentor(
        inference,
        {},
        {"conversational_tool_loop": ConversationalToolLoopRecipeAdapter()},
        MockDateTimeService(datetime(case.get("clock_year", 2026), 1, 1, tzinfo=timezone.utc)),
        event_log=log,
        tools=tools,
        grants=[FsRead],
        access_control=access,
        capability_envelope=envelope,
        budget_policy=BudgetPolicy(hard_limit=case.get("limit"), soft_limit=case.get("soft_limit")),
        **kwargs,
    )
    if case["mode"] == "tool_loop":
        await runtime.run_tool_loop(ToolLoopCommand(prompt="Original task"))
        report = {
            "calls": len(calls),
            "host_checked": bool(access.checks),
            "denied": any("Permission denied" in str(e.payload) for e in log.query()),
        }
    elif case["mode"] == "recipe":
        result = await runtime.run_recipe(
            RunRecipeCommand(
                name="conversational_tool_loop", prompt="Original task", max_iterations=3
            )
        )
        report = {
            "calls": len(calls),
            "host_checked": bool(access.checks),
            "prompt_received": any(
                m.content == "Original task" for m in inference.requests[0].messages
            ),
            "schemas_received": bool(inference.requests[0].tools),
            "status": result.status,
            "text": result.text,
            "uses_host_environment": (
                "MECHA_INFERENCE_TIMEOUT_SECONDS" in environment_keys
                and "MECHA_INFERENCE_PROGRESS_TICK_SECONDS" in environment_keys
            ),
            "requests": len(inference.requests),
            "budget_spent": result.fields["budget_spent"],
            "priced_units": runtime.cost_accountant.report().units,
            "reported_units": result.cost_units,
            "blocked_components": sum(
                status == "blocked" for status in result.fields["component_statuses"].values()
            ),
            "failed_components": sum(
                status == "failed" for status in result.fields["component_statuses"].values()
            ),
            "tool_parent_ids": [
                e.payload["parent_node_id"]
                for e in log.query()
                if e.type in {"core:tool_call", "core:tool_result"}
            ],
            "evidence_received": any(
                m.role == Role.TOOL and m.content == "evidence:original"
                for m in inference.requests[-1].messages
            ),
        }
    else:
        verb = GraphWalkVerb()
        report = await verb.run(
            GraphWalkCommand(
                nodes=[
                    {
                        "id": "first",
                        "kind": "infer",
                        "payload": {"prompt": "probe", "cost_units": 2},
                    },
                    {
                        "id": "second",
                        "kind": "infer",
                        "depends_on": ["first"],
                        "payload": {"prompt": "probe again", "cost_units": 2},
                    },
                ]
            ),
            runtime,
        )
        if case.get("continue"):
            report = await verb.run(GraphWalkCommand(action="continue"), runtime)
        if case.get("restart"):
            report = await verb.run(
                GraphWalkCommand(
                    run_id="second-independent",
                    nodes=[
                        {
                            "id": "new",
                            "kind": "infer",
                            "payload": {"prompt": "new task", "cost_units": 2},
                        }
                    ],
                ),
                runtime,
            )
        session = runtime.graph_walk_session
        report = {
            **report,
            "requests": len(inference.requests),
            "shared_log": session["executor"].event_log is runtime.event_log,
            "has_graph_events": any(e.type == "core:graph_node_start" for e in log.query()),
            "filesystem_shared": hasattr(runtime, "filesystem")
            and runtime.filesystem is kwargs.get("filesystem"),
        }
    for key, value in case["expect"].items():
        assert report[key] == value, f"{case['id']}: {key}: {report[key]!r} != {value!r}"

    return report
